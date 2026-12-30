"""The ffmpeg renderer and media probing, against tiny generated sources.

Every check samples pixels (or sound levels) of the rendered file at frames the timeline says
something happens, so the renderer is held to the same semantics as the player.
"""

import json
import shutil
import subprocess

import pytest

from productions import render
from productions.probe import probe_media
from productions.render import ProductionRenderError, render_timeline
from productions.runner import run_program

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="ffmpeg and ffprobe required")

W, H, FPS = 320, 180, 24


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("production-media")
    # 3 s red clip with a tone, 24 fps.
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=320x180:r=24:d=3", "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(d / "red.mp4"))
    # 4 s blue clip at another size and rate, without sound.
    _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=640x360:r=30:d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(d / "blue.mp4"))
    # 2 s clip: red for the first second, blue for the second; with a tone.
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=320x180:r=24:d=1", "-f", "lavfi",
            "-i", "color=c=blue:s=320x180:r=24:d=1", "-f", "lavfi", "-i", "sine=f=330:d=2",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(d / "halves.mp4"))
    # A still with four colored quadrants: red | lime over blue | white.
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=100x100", "-f", "lavfi", "-i", "color=c=lime:s=100x100",
            "-f", "lavfi", "-i", "color=c=blue:s=100x100", "-f", "lavfi", "-i", "color=c=white:s=100x100",
            "-filter_complex", "[0][1]hstack[top];[2][3]hstack[bot];[top][bot]vstack", "-frames:v", "1",
            str(d / "quad.png"))
    # 10 s of tone, sound only.
    _ffmpeg("-f", "lavfi", "-i", "sine=f=220:d=10", "-c:a", "aac", str(d / "tone.m4a"))
    return d


def _take(tid, mid, **facts):
    base = {"id": tid, "media_id": mid, "media_hash": f"h{mid}", "label": tid, "marks": {}}
    base.update(facts)
    return base


SLOTS = {
    "red": {"kind": "clip", "takes": [_take("r", 1, duration=3.0, width=320, height=180, fps=24.0, has_audio=True)]},
    "blue": {"kind": "clip", "takes": [_take("b", 2, duration=4.0, width=640, height=360, fps=30.0,
                                             has_audio=False)]},
    "halves": {"kind": "clip", "takes": [_take("h", 3, duration=2.0, width=320, height=180, fps=24.0,
                                               has_audio=True)]},
    "quad": {"kind": "still", "takes": [_take("q", 4, duration=None, width=200, height=200, fps=None,
                                              has_audio=False)]},
    "tone": {"kind": "audio", "takes": [_take("t", 5, duration=10.0, width=None, height=None, fps=None,
                                              has_audio=True)]},
}


def _paths(d):
    return {1: d / "red.mp4", 2: d / "blue.mp4", 3: d / "halves.mp4", 4: d / "quad.png", 5: d / "tone.m4a"}


async def _render(media, tmp_path, body, edits=None, name="out.mp4"):
    src = f"@production(width={W}, height={H}, fps={FPS}, background=\"#202020\")\ndef build(p):\n" + body
    tl = await run_program(program_source=src, slots=SLOTS, edits=edits)
    out = tmp_path / name
    result = await render_timeline(tl, media_paths=_paths(media), out_path=out)
    return tl, result, out


def _frames(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    size = W * H * 3
    return [raw[i:i + size] for i in range(0, len(raw), size)]


def px(frames, n, x, y):
    f = frames[n]
    i = (y * W + x) * 3
    return tuple(f[i:i + 3])


def near(actual, expected, tol=14):
    return all(abs(a - e) <= tol for a, e in zip(actual, expected))


def _streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def _peak_db(path, start, end):
    """Max level in dB of the rendered sound between two times."""
    out = subprocess.run(["ffmpeg", "-v", "info", "-nostats", "-ss", str(start), "-t", str(end - start),
                          "-i", str(path), "-map", "0:a", "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    for line in out.splitlines():
        if "max_volume:" in line:
            return float(line.split("max_volume:")[1].split("dB")[0])
    raise AssertionError(out[-500:])


RED, BLUE, LIME, WHITE, BG, YELLOW = (255, 0, 0), (0, 0, 255), (0, 255, 0), (255, 255, 255), (32, 32, 32), (255, 255, 0)


async def test_cuts_dissolve_wipe_dip_and_layers(media, tmp_path):
    body = (
        "    p.card('c', dur=1.0, color='#FFFF00')\n"
        "    a = p.shot('a', 'red', transition=('dissolve', 0.5))\n"            # 0.5 .. 3.5
        "    b = p.shot('b', 'blue', src=(0, 2), transition=('wipe', 0.5))\n"  # 3.0 .. 5.0
        "    p.layer('l', 'quad', over=b, crop={'x': 0.5, 'y': 0, 'w': 0.5, 'h': 0.5},\n"
        "            box={'x': 10, 'y': 10, 'w': 50, 'h': 50}, opacity=0.5)\n"
        "    p.shot('s', 'quad', dur=1.0, transition=('dip', 0.5, '#FFFFFF'))\n"  # dip 4.75 .. 5.25, still 5 .. 6
    )
    tl, result, out = await _render(media, tmp_path, body)
    assert tl["duration"] == 6.0
    assert result["duration"] == 6.0 and (result["width"], result["height"], result["fps"]) == (W, H, FPS)
    info = _streams(out)
    kinds = [s["codec_type"] for s in info["streams"]]
    assert kinds == ["video", "audio"]
    video = info["streams"][0]
    assert video["codec_name"] == "h264" and video["pix_fmt"] == "yuv420p" and video["r_frame_rate"] == "24/1"
    assert abs(float(info["format"]["duration"]) - 6.0) <= 1 / FPS + 0.03
    frames = _frames(out)
    assert len(frames) == 144

    assert near(px(frames, 6, 160, 90), YELLOW)
    # Dissolve: frame 18 is t=0.75, halfway through the 0.5 s dissolve that starts at 0.5.
    assert near(px(frames, 18, 160, 90), (255, 128, 0), tol=18)
    assert near(px(frames, 48, 160, 90), RED)
    # Wipe: frame 78 is t=3.25, halfway: the left half shows the incoming blue.
    assert near(px(frames, 78, 40, 150), BLUE) and near(px(frames, 78, 280, 150), RED)
    # Layer: the lime quadrant at half opacity over blue, only inside its box.
    assert near(px(frames, 90, 35, 35), (0, 128, 128), tol=18)
    assert near(px(frames, 90, 100, 100), BLUE)
    # Dip: b fades to white over its last 0.25 s; frame 117 (t=4.875) is halfway (layers are
    # dipped too). The still fades up from white over its first 0.25 s; frame 123 is halfway.
    assert near(px(frames, 113, 160, 90), BLUE)
    assert near(px(frames, 117, 160, 90), (128, 128, 255), tol=18)
    assert near(px(frames, 117, 35, 35), (128, 191, 191), tol=22)
    assert near(px(frames, 120, 80, 45), WHITE)
    assert near(px(frames, 123, 80, 45), (255, 128, 128), tol=18)
    # After the dip: the four-color still fills the 16:9 frame (cropped top and bottom).
    assert near(px(frames, 130, 80, 45), RED) and near(px(frames, 130, 240, 45), LIME)
    assert near(px(frames, 130, 80, 135), BLUE) and near(px(frames, 130, 240, 135), WHITE)


async def test_crop_box_fit_and_background(media, tmp_path):
    body = (
        "    q = p.take('quad')\n"
        "    p.shot('top-right', 'quad', dur=0.5, crop={'x': 0.5, 'y': 0, 'w': 0.5, 'h': 0.5})\n"
        "    p.shot('boxed', 'quad', dur=0.5, box={'x': 0, 'y': 0, 'w': 160, 'h': 90})\n"
        "    p.shot('fitted', 'quad', dur=0.5, fit='fit')\n"
        "    p.shot('offscreen', 'quad', dur=0.5, box={'x': -100, 'y': -100, 'w': 200, 'h': 200})\n"
    )
    _, _, out = await _render(media, tmp_path, body)
    frames = _frames(out)
    assert len(frames) == 48
    # The crop rect of the source is scaled to fill the box (here the whole frame).
    for x, y in ((5, 5), (160, 90), (314, 174)):
        assert near(px(frames, 6, x, y), LIME)
    # A box puts the whole picture there; the rest shows the background.
    assert near(px(frames, 18, 30, 20), RED) and near(px(frames, 18, 130, 20), LIME)
    assert near(px(frames, 18, 30, 70), BLUE) and near(px(frames, 18, 130, 70), WHITE)
    assert near(px(frames, 18, 250, 140), BG)
    # Fit letterboxes a square into 16:9: bars of background left and right.
    assert near(px(frames, 30, 20, 90), BG) and near(px(frames, 30, 300, 90), BG)
    assert near(px(frames, 30, 100, 40), RED) and near(px(frames, 30, 220, 140), WHITE)
    # A box partly outside the frame shows only its visible part: the white quadrant.
    assert near(px(frames, 42, 50, 50), WHITE) and near(px(frames, 42, 150, 50), BG)


async def test_retime_hold_and_mixed_sources(media, tmp_path):
    body = (
        "    p.shot('slow', 'halves', dur=4.0)\n"                         # 0..4, speed 0.5
        "    p.shot('held', 'halves', hold=True, src=(1.5, 1.5), dur=1.0)\n"  # 4..5, blue
        "    p.shot('part', 'halves', src=(0.5, 1.5))\n"                  # 5..6, red then blue
    )
    tl, _, out = await _render(media, tmp_path, body)
    frames = _frames(out)
    assert len(frames) == 144
    assert {i["id"]: i["speed"] for i in tl["tracks"][2]["items"]} == {"slow": 0.5, "held": 0.0, "part": 1.0}
    assert near(px(frames, 40, 160, 90), RED)    # t=1.67 -> source 0.83
    assert near(px(frames, 56, 160, 90), BLUE)   # t=2.33 -> source 1.17
    assert near(px(frames, 100, 160, 90), BLUE)  # held frame
    assert near(px(frames, 124, 160, 90), RED)   # t=5.17 -> source 0.67
    assert near(px(frames, 140, 160, 90), BLUE)  # t=5.83 -> source 1.33


async def test_text_lands_where_and_when_the_timeline_says(media, tmp_path):
    body = (
        "    a = p.shot('a', 'blue', src=(0, 2))\n"
        "    p.text('t', 'IIIIIIIIII', at=0.5, dur=1.0, style='title', size=120)\n"
    )
    tl, _, out = await _render(media, tmp_path, body)
    assert tl["tracks"][0]["items"][0]["frames"]["full"]
    frames = _frames(out)

    def bright(n):
        f = frames[n]
        return sum(1 for i in range(0, len(f), 3) if f[i] > 200 and f[i + 1] > 200 and f[i + 2] > 200)

    assert bright(6) == 0 and bright(40) == 0
    assert bright(24) > 300


async def test_sound_follows_the_timeline(media, tmp_path):
    body = (
        "    a = p.shot('a', 'red')\n"                                          # sound 0..3
        "    b = p.shot('b', 'red', mute=True)\n"                               # silent 3..6
        "    p.shot('c', 'blue', src=(0, 2))\n"                                 # no sound 6..8
        "    p.audio('m', 'tone', at=6, src=(0, 2), envelope=[(6.5, 0), (7.0, -30)])\n"
    )
    _, _, out = await _render(media, tmp_path, body)
    assert _peak_db(out, 0.5, 2.5) > -19.5  # the source tone peaks at -18 dB
    assert _peak_db(out, 3.5, 5.5) < -60
    assert _peak_db(out, 6.1, 6.4) > -19.5
    assert _peak_db(out, 7.2, 7.9) < -24


async def test_sounds_that_add_up_do_not_clip(media, tmp_path):
    body = ("    p.shot('a', 'red', mute=True)\n"
            "    p.audio('m', 'tone', at=0, src=(0, 3), gain_db=14)\n    p.audio('n', 'tone', at=0, src=(0, 3), gain_db=16)\n")
    _, _, out = await _render(media, tmp_path, body)
    assert -2.5 < _peak_db(out, 0.5, 2.5) < -0.2


async def test_hand_edits_change_the_render(media, tmp_path):
    body = "    p.shot('a', 'red')\n    p.shot('b', 'halves')\n"
    _, _, out = await _render(media, tmp_path, body, edits={"overrides": {"a": {"mute": True, "dur_delta": -2.0},
                                                                          "b": {"in_delta": 1.0}}})
    frames = _frames(out)
    assert len(frames) == 48  # 1 s of a, 1 s of b
    assert near(px(frames, 30, 160, 90), BLUE)  # b starts at source 1.0: the blue half
    assert _peak_db(out, 0.1, 0.9) < -60


async def test_silent_and_empty_timelines_still_have_sound_and_a_frame(media, tmp_path):
    _, result, out = await _render(media, tmp_path, "    p.card('c', dur=0.5, color='#000000')\n")
    kinds = [s["codec_type"] for s in _streams(out)["streams"]]
    assert kinds == ["video", "audio"]
    _, result, out = await _render(media, tmp_path, "    pass\n", name="empty.mp4")
    assert result["duration"] == pytest.approx(1 / FPS, abs=1e-3)
    assert len(_frames(out)) == 1


async def test_missing_media_is_a_clear_error(media, tmp_path):
    src = f"@production(width={W}, height={H}, fps={FPS})\ndef build(p):\n    p.shot('a', 'red')\n"
    tl = await run_program(program_source=src, slots=SLOTS)
    with pytest.raises(ProductionRenderError, match="media 1"):
        await render_timeline(tl, media_paths={}, out_path=tmp_path / "x.mp4")
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    with pytest.raises(ProductionRenderError, match="ffmpeg failed"):
        await render_timeline(tl, media_paths={1: broken}, out_path=tmp_path / "y.mp4")
    assert not (tmp_path / "y.mp4").exists()


async def test_probe_media(media):
    clip = await probe_media(media / "red.mp4")
    assert clip["kind"] == "clip" and clip["has_audio"] is True
    assert (clip["width"], clip["height"], clip["fps"]) == (320, 180, 24.0)
    assert clip["duration"] == pytest.approx(3.0, abs=0.1)
    silent = await probe_media(media / "blue.mp4")
    assert silent["has_audio"] is False and silent["fps"] == 30.0
    still = await probe_media(media / "quad.png")
    assert still == {"kind": "still", "duration": None, "width": 200, "height": 200, "fps": None,
                     "has_audio": False}
    sound = await probe_media(media / "tone.m4a")
    assert sound["kind"] == "audio" and sound["duration"] == pytest.approx(10.0, abs=0.1)


async def test_a_frame_asked_for_past_the_last_frame_shows_the_last_frame(media, tmp_path):
    # The take says 2.2 s (sound can run longer than the picture); the video's last frame is blue.
    slots = {"halves": {"kind": "clip", "takes": [_take("h", 3, duration=2.2, width=320, height=180, fps=24.0,
                                                        has_audio=True)]}}
    src = (f"@production(width={W}, height={H}, fps={FPS})\ndef build(p):\n"
           "    p.shot('held', 'halves', hold=True, src=(2.15, 2.15), dur=0.5)\n"
           "    p.shot('tail', 'halves', src=(2.05, 2.2), dur=0.5)\n")
    tl = await run_program(program_source=src, slots=slots)
    out = tmp_path / "tail.mp4"
    await render_timeline(tl, media_paths=_paths(media), out_path=out)
    frames = _frames(out)
    assert len(frames) == 24
    assert near(px(frames, 6, 160, 90), BLUE) and near(px(frames, 18, 160, 90), BLUE)


async def test_clip_sound_follows_speed_and_is_silent_during_a_freeze(media, tmp_path):
    body = "    p.shot('a', 'red', src=(0, 2))\n    p.shot('b', 'red', src=(0, 2))\n"
    edits = {"overrides": {"a": {"freeze": 1.0}, "b": {"speed": 2.0}}}
    tl, _, out = await _render(media, tmp_path, body, edits=edits)
    assert tl["duration"] == 4.0  # a: 2 s + 1 s held; b: 1 s at 2x
    assert _peak_db(out, 0.2, 1.8) > -19.5
    assert _peak_db(out, 2.1, 2.9) < -60
    assert _peak_db(out, 3.1, 3.9) > -19.5


def _shots(tl):
    return next(t for t in tl["tracks"] if t["id"] == "V1")["items"]


async def test_a_shot_moves_over_its_picture_from_its_first_frame_to_its_last(media, tmp_path):
    body = """
    p.shot("pan", "quad", dur=1, move=("right", 1.0))
    p.shot("in", "quad", dur=1, box={"x": 0, "y": 0, "w": 90, "h": 90}, move=("in", 1.0))
    p.shot("clip", "blue", src=(0, 1), move="out")
"""
    tl, result, out = await _render(media, tmp_path, body)
    assert [i.get("move") for i in _shots(tl)] == [
        {"kind": "right", "amount": 1.0}, {"kind": "in", "amount": 1.0}, {"kind": "out", "amount": 0.15}]
    f = _frames(out)
    assert len(f) == 3 * FPS
    left, right = 10, W - 11
    # The view starts at the left half of the picture and ends at the right half.
    assert near(px(f, 0, left, 10), (255, 0, 0)) and near(px(f, 0, right - 20, 10), (255, 0, 0))
    assert near(px(f, FPS - 1, left + 20, 10), (0, 255, 0)) and near(px(f, FPS - 1, right, 10), (0, 255, 0))
    # It moves inside its own area, and what is beside that stays the background.
    assert near(px(f, FPS, 40, 5), (255, 0, 0)) and near(px(f, 2 * FPS - 1, 40, 5), (255, 0, 0))
    assert near(px(f, 2 * FPS - 1, 130, 45), (0x20, 0x20, 0x20))
    assert near(px(f, 2 * FPS + 3, 80, 45), (0, 0, 255))


async def test_a_picture_is_adjusted_and_what_is_beside_it_is_not(media, tmp_path):
    body = """
    p.shot("gray", "red", src=(0, 1), adjust={"saturation": -1})
    p.shot("warm", "quad", dur=1, fit="fit", adjust={"warmth": -1, "brightness": -0.5})
"""
    tl, result, out = await _render(media, tmp_path, body, {"overrides": {"gray": {"adjust": {"saturation": -1, "contrast": 0.5}}}})
    it = {i["id"]: i for i in _shots(tl)}
    assert it["gray"]["adjust"] == {"contrast": 0.5, "saturation": -1.0} and "adjust" in it["gray"]["edited"]
    f = _frames(out)
    want = 0.213 * 255  # contrast pushes red up and the rest to nothing, which is then made gray
    assert near(px(f, 3, 80, 45), (want, want, want))
    # White, darker by a quarter and colder; the bars beside the picture stay as they are.
    white = 255 * 0.75
    assert near(px(f, FPS + 3, 200, 150), (white * 0.85, white, min(255, white * 1.15)))
    assert near(px(f, FPS + 3, 5, 45), (0x20, 0x20, 0x20))


async def test_a_wrong_hand_adjustment_or_movement_is_set_aside():
    src = "@production(width=160, height=90, fps=24)\ndef build(p):\n    p.shot('a', 'quad', dur=1, move='in')\n"
    tl = await run_program(program_source=src, slots=SLOTS, edits={"overrides": {"a": {"adjust": {"glow": 1}, "move": {"kind": "none"}}}})
    a = _shots(tl)[0]
    assert "adjust" not in a and "move" not in a and a["base"]["move"] == {"kind": "in", "amount": 0.15}
    assert any("adjustment was set aside" in w for w in tl["warnings"])


async def test_a_picture_put_on_top_by_hand_is_where_and_when_it_was_put(media, tmp_path):
    edits = {"added": {"top": {"kind": "layer", "slot": "quad", "over": "a"}},
             "overrides": {"top": {"place": {"x": 0.5, "y": 0.5, "w": 0.25}, "from_delta": 0.5, "opacity": 0.5}}}
    _, _, out = await _render(media, tmp_path, '    p.shot("a", "blue", src=(0, 1))\n', edits)
    f = _frames(out)
    assert near(px(f, 6, 140, 70), (0, 0, 255)) and near(px(f, 18, 140, 70), (127, 0, 127), 20)
    assert near(px(f, 18, 115, 70), (0, 0, 255))  # 80 pixels wide around the middle


async def test_a_see_through_picture_stays_so_while_it_wipes_in(media, tmp_path):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red@0.0:s=100x100,format=rgba", "-frames:v", "1",
                    str(media / "clear.png")], check=True)
    slots = {**SLOTS, "clear": {"kind": "still", "takes": [_take("c", 9, duration=None, width=100, height=100, fps=None, has_audio=False)]}}
    src = (f'@production(width={W}, height={H}, fps={FPS})\ndef build(p):\n    p.shot("a", "red", src=(0, 1))\n'
           '    b = p.shot("b", "blue", src=(0, 2), transition=("wipe", 1))\n    p.layer("logo", "clear", over=b)\n')
    # In a video saved before, too, when it was put there or moved by hand since.
    for rules, edits in ((None, {}), (4, {"overrides": {"logo": {"place": {"x": 0.5, "y": 0.5, "w": 0.5}}}})):
        tl = await run_program(program_source=src, slots=slots, edits=edits, rules=rules)
        out = tmp_path / "wipe.mp4"
        await render_timeline(tl, media_paths={**_paths(media), 9: media / "clear.png"}, out_path=out)
        f = _frames(out)
        assert near(px(f, 12, 110, 90), (0, 0, 255)) and near(px(f, 30, 160, 90), (0, 0, 255))


# -- strips of frames ------------------------------------------------------------------------

COUNTED = 96


def _counted_clip(path, *args, inputs=(), filters="null"):
    """A 24 fps clip with one key frame whose frame n shows n in black and white: eight upright bars, one a bit."""
    bars = {bit: bytes([255 if bit else 0]) * 16 for bit in (0, 1)}
    raw = b"".join(b"".join(bars[n >> k & 1] for k in range(8)) * 64 for n in range(COUNTED))
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-f", "rawvideo", "-pix_fmt", "gray", "-s", "128x64", "-r", "24", "-i", "-",
                    "-vf", filters, "-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "ultrafast", "-g", "999", "-bf", "2",
                    "-pix_fmt", "yuv420p", *args, str(path)], input=raw, check=True, capture_output=True)
    return path


def _numbers(strip, count):
    """Which frame of a counted clip each picture of a strip is."""
    from PIL import Image

    img = Image.open(strip).convert("L")
    assert img.size == (128 * count, 64)
    return [sum((img.getpixel((i * 128 + k * 16 + 8, 32)) > 127) << k for k in range(8)) for i in range(count)]


def _stamps(path):
    """When each frame comes on screen, in the file's own time."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=best_effort_timestamp_time:format=start_time",
                          "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout
    info = json.loads(out)
    start = float(info["format"]["start_time"])
    stamps = sorted(float(f["best_effort_timestamp_time"]) - start for f in info["frames"])
    assert len(stamps) == COUNTED
    return stamps


def _on_screen(stamps, t):
    """The last frame stamped at or before `t`; before the first, the first."""
    return max(0, sum(s <= t + render.FRAME_TOLERANCE for s in stamps) - 1)


TONE = ("-f", "lavfi", "-i", "sine=f=330:d={}")
COUNTED_CLIPS = {
    "even.mp4": {},
    # The first 40 frames as they come, then each stays three times as long.
    "uneven.mp4": {"filters": "setpts='if(lt(N,40),N,40+(N-40)*3)/(24*TB)'"},
    "uneven.mkv": {"filters": "setpts='(N+mod(N,3)*0.4+floor(N/30)*20)/(24*TB)'"},
    # The picture starts 0.7 s after the sound; the whole file starts at 1.4 s.
    "late.mp4": {"inputs": [a.format(4) for a in TONE], "filters": "setpts='PTS+0.7/TB'", "args": ["-map", "1:v", "-map", "0:a"]},
    "late.mkv": {"args": ["-output_ts_offset", "1.4"]},
    # The sound goes on for 3 s after the last frame, which stays.
    "short.mp4": {"inputs": [a.format(7) for a in TONE], "args": ["-map", "1:v", "-map", "0:a"]},
}


@pytest.mark.parametrize("per_seek", [1000.0, 0.0], ids=["one-pass", "seeking"])
@pytest.mark.parametrize("name", COUNTED_CLIPS)
async def test_a_strip_shows_the_frame_on_screen_at_each_time(name, per_seek, tmp_path, monkeypatch):
    spec = dict(COUNTED_CLIPS[name])
    clip = _counted_clip(tmp_path / name, *spec.pop("args", ()), **spec)
    duration, stamps = (await probe_media(clip))["duration"], _stamps(clip)
    monkeypatch.setattr(render, "SECONDS_PER_SEEK", per_seek)
    for count in (1, 7, 24):
        out = tmp_path / f"{count}.jpg"
        await render.render_frames_sprite(clip, out, duration=duration, width=128, height=64, count=count, frame_height=64)
        assert _numbers(out, count) == [_on_screen(stamps, (i + 0.5) * duration / count) for i in range(count)]


async def test_a_sought_frame_is_not_moved_by_the_ticks_of_its_stream(tmp_path, monkeypatch):
    clip = _counted_clip(tmp_path / "coarse.avi", "-bf", "0")
    out = tmp_path / "at.jpg"
    monkeypatch.setattr(render, "SECONDS_PER_SEEK", 0.0)
    # Just before a frame, just after it, and between two.
    times = [k / 24 + d for k in (30, 37, 50, 71) for d in (-0.003, 0.003, 0.02)]
    await render.render_frames_at(clip, out, times=times, duration=4.0, width=128, height=64, frame_height=64)
    assert _numbers(out, len(times)) == [_on_screen(_stamps(clip), t) for t in times]


async def test_frames_at_given_times_come_in_the_order_asked(tmp_path):
    clip = _counted_clip(tmp_path / "even.mp4")
    out = tmp_path / "at.jpg"
    # On a frame's own stamp, just before the next one, twice the same, past the end; then out of order.
    for times, frames in (([0.0, 0.5, 0.53, 0.53, 1.0, 3.99, 9.0], [0, 12, 12, 12, 24, 95, 95]), ([2.0, 0.5, 9.0], [48, 12, 95])):
        await render.render_frames_at(clip, out, times=times, duration=4.0, width=128, height=64, frame_height=64)
        assert _numbers(out, len(times)) == frames


async def test_a_clip_is_read_once_unless_seeking_is_cheaper(tmp_path, monkeypatch):
    class Asked(Exception):
        pass

    async def asked(*args, **kwargs):
        raise Asked(args.count("-i"))

    monkeypatch.setattr(render.asyncio, "create_subprocess_exec", asked)

    async def reads(duration, count):
        with pytest.raises(Asked) as found:
            await render.render_frames_sprite(tmp_path / "clip.mp4", tmp_path / "s.jpg", duration=duration, width=128, height=64,
                                              count=count, frame_height=64)
        return found.value.args[0]

    # What the editor asks for: four frames a second up to 64. Up to six minutes that is one read.
    assert await reads(4.0, 16) == 1
    assert await reads(300.0, 64) == 1
    assert await reads(3600.0, 64) == 64
    # A few frames of a long recording are sought.
    assert await reads(30.0, 5) == 1
    assert await reads(120.0, 5) == 5
