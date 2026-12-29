"""The frame grid and the picture's shape, checked frame by frame on rendered files.

The sources are clips whose every frame paints its own frame number as a color, so each frame
of a render says which source frame it shows. The rule being held: at timeline frame k inside
an item, the picture is the source frame on screen at ``src_in + (k / fps - start) * speed``
(the last frame whose timestamp is at or before that time), and cuts, transitions and text
land on exactly the frames the timeline document says.
"""

import math
import shutil
import subprocess

import pytest

from productions.probe import probe_media
from productions.render import render_timeline
from productions.runner import run_program
from productions.text import ensure_text_images

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="ffmpeg and ffprobe required")

W, H, FPS = 128, 72, 24
TOLERANCE = 0.001  # a frame stamped this little after a time counts as on screen at it


def _ffmpeg(*args):
    subprocess.run(["nice", "ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


def _numbered(path, rate, seconds, size="128x72"):
    """A clip whose frame n is the color R = 8 + 8 * (n mod 30), B = 40 + 60 * (n div 30)."""
    _ffmpeg("-f", "lavfi", "-i", f"nullsrc=s={size}:r={rate}:d={seconds},format=rgb24,"
            "geq=r='8+8*mod(N\\,30)':g='0':b='40+60*trunc(N/30)'",
            "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", "-g", "12", str(path))
    return path


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("frames-media")
    _numbered(d / "n24.mp4", 24, 4)
    _numbered(d / "n30.mp4", 30, 4)
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=128x72:r=24:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(d / "black.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "color=c=white:s=128x72:r=24:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(d / "white.mp4"))
    # Red on the left half, blue on the right, the edge on a chroma sample boundary.
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=32x36:d=1[a];color=c=blue:s=32x36:d=1[b];[a][b]hstack",
            "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", "-frames:v", "1", str(d / "edge.mp4"))
    # 96x72 stored, shown 4:3 wider: 128x72 on screen. Red left half, blue right half.
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=48x72:r=24:d=1[a];color=c=blue:s=48x72:r=24:d=1[b];"
            "[a][b]hstack,setsar=4/3", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(d / "wide.mp4"))
    # A still with four colored quadrants: red | lime over blue | white.
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=100x100", "-f", "lavfi", "-i", "color=c=lime:s=100x100",
            "-f", "lavfi", "-i", "color=c=blue:s=100x100", "-f", "lavfi", "-i", "color=c=white:s=100x100",
            "-filter_complex", "[0][1]hstack[top];[2][3]hstack[bot];[top][bot]vstack", "-frames:v", "1",
            str(d / "quad.png"))
    return d


FILES = {1: "n24.mp4", 2: "n30.mp4", 3: "black.mp4", 4: "white.mp4", 5: "edge.mp4", 6: "wide.mp4", 7: "quad.png"}
SLOT_OF = {1: "n24", 2: "n30", 3: "black", 4: "white", 5: "edge", 6: "wide", 7: "quad"}


async def _slots(media):
    slots = {}
    for mid, name in FILES.items():
        facts = await probe_media(media / name)
        take = {"id": f"{SLOT_OF[mid]}1", "media_id": mid, "media_hash": f"h{mid}", "label": name, "marks": {},
                **{k: facts[k] for k in ("duration", "width", "height", "fps", "has_audio")}}
        slots[SLOT_OF[mid]] = {"kind": facts["kind"], "takes": [take]}
    return slots


async def _render(media, tmp_path, body, edits=None, slots=None):
    src = f"@production(width={W}, height={H}, fps={FPS}, background=\"#000000\")\ndef build(p):\n" + body
    tl = await run_program(program_source=src, slots=slots or await _slots(media), edits=edits)
    ensure_text_images(tl, tmp_path / "text")
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={m: media / f for m, f in FILES.items()}, text_dir=tmp_path / "text",
                          out_path=out)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    size = W * H * 3
    return tl, [raw[i:i + size] for i in range(0, len(raw), size)]


def _px(frame, x, y):
    i = (y * W + x) * 3
    return tuple(frame[i:i + 3])


def _number(frame):
    """The source frame number a frame shows, or None for a picture that is not a numbered clip."""
    r, g, b = _px(frame, W // 2, H // 2)
    if g > 60:
        return None
    return round((r - 8) / 8) + 30 * round((b - 40) / 60)


def _main(tl):
    return next(t for t in tl["tracks"] if t["id"] == "V1")["items"]


def _items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


def _expected(tl, k, rates):
    """The source frame the timeline says shows at frame k, or None on a card."""
    t = k / FPS
    item = next(i for i in _main(tl) if i["start"] - 1e-6 <= t < i["start"] + i["duration"] - 1e-6)
    if item["kind"] != "clip":
        return None
    if item["hold"]:
        s = item["src_in"]
    else:
        played = round((item["duration"] - item["freeze"]) * FPS)
        j = min(k - round(item["start"] * FPS), played - 1)
        s = item["src_in"] + j / FPS * item["speed"]
    rate = rates[item["slot"]]
    return math.floor((s + TOLERANCE) * rate)


def _on_grid(tl):
    for item in (i for t in tl["tracks"] for i in t["items"]):
        for key in ("start", "duration"):
            assert abs(item[key] * FPS - round(item[key] * FPS)) < 1e-4, (item["id"], key, item[key])
        tr = item.get("transition") or {}
        assert abs(tr.get("duration", 0) * FPS - round(tr.get("duration", 0) * FPS)) < 1e-4


async def test_every_frame_shows_the_source_frame_the_timeline_says(media, tmp_path):
    body = (
        "    p.shot('in', 'n24', src=(0.52, 1.52))\n"                # not on the source grid
        "    p.shot('held', 'n24', src=(1.3, 2), hold=True, dur=0.5)\n"
        "    p.card('odd', dur=1.01, color='#00FF00')\n"              # an odd length before a cut
        "    p.shot('after', 'n24', src=(0, 1))\n"
        "    p.shot('off30', 'n30', src=(0.5, 1.5))\n"                # a 30 fps take in 24 fps
        "    p.shot('fast', 'n24', src=(0.1, 2.1), dur=1.25)\n"       # retimed to 1.6x
        "    p.shot('slow', 'n30', src=(1.0, 1.7), dur=1.0)\n"        # retimed to 0.7x
    )
    tl, frames = await _render(media, tmp_path, body)
    _on_grid(tl)
    it = _items(tl)
    assert it["after"]["start"] == pytest.approx(60 / 24)  # the 1.01 s card is 24 frames
    assert it["fast"]["speed"] == pytest.approx(1.6) and it["slow"]["speed"] == pytest.approx(0.7)
    assert len(frames) == round(tl["duration"] * FPS)
    rates = {"n24": 24, "n30": 30}
    got = [_number(f) for f in frames]
    want = [_expected(tl, k, rates) for k in range(len(frames))]
    assert got == want
    # Spot checks against the plain arithmetic.
    assert got[0] == 12 and got[23] == 35          # floor(0.52 * 24) = 12, not 13
    assert set(got[24:36]) == {31}                  # the frame on screen at 1.3 s
    assert got[36:60] == [None] * 24 and got[60] == 0


async def test_hand_speed_freeze_and_a_held_frames_in_point(media, tmp_path):
    body = (
        "    p.shot('a', 'n24', src=(0.5, 1.5))\n"
        "    p.shot('held', 'n24', src=(1.0, 1.0), hold=True, dur=0.5)\n"
        "    p.shot('b', 'n30', src=(0.2, 1.2))\n"
    )
    edits = {"overrides": {"a": {"freeze": 0.5, "out_delta": -0.25}, "held": {"in_delta": 0.5},
                           "b": {"speed": 2.0}}}
    tl, frames = await _render(media, tmp_path, body, edits=edits)
    _on_grid(tl)
    it = _items(tl)
    assert it["a"]["freeze"] == 0.5 and it["a"]["duration"] == pytest.approx(1.25)
    assert it["held"]["src_in"] == 1.5 and it["held"]["edited"] == ["in_delta"]
    assert it["b"]["speed"] == 2.0 and it["b"]["duration"] == 0.5
    got = [_number(f) for f in frames]
    assert got == [_expected(tl, k, {"n24": 24, "n30": 30}) for k in range(len(frames))]
    assert got[17] == 29 and set(got[18:30]) == {29}   # a's last frame holds for the freeze
    assert set(got[30:42]) == {36}                      # the held frame, moved by hand to 1.5 s
    assert got[42:54] == [6 + math.floor(2.5 * k + 1e-9) for k in range(12)]  # 30 fps at 2x


async def test_dissolve_wipe_and_dip_ramp_on_the_frames_the_timeline_says(media, tmp_path):
    body = (
        "    p.shot('a', 'black', src=(0, 1.25))\n"
        "    p.shot('b', 'white', src=(0, 1.5), transition=('dissolve', 0.5))\n"
        "    p.shot('c', 'black', src=(0, 1.5), transition=('wipe', 0.5))\n"
        "    p.shot('d', 'white', src=(0, 1.0), transition=('dip', 0.5, '#000000'))\n"
    )
    tl, frames = await _render(media, tmp_path, body)
    _on_grid(tl)
    it = _items(tl)
    b, c, d = it["b"], it["c"], it["d"]
    assert b["start"] == pytest.approx(1.25 - 0.5) and c["start"] == pytest.approx(b["start"] + 1.5 - 0.5)
    # The dip does not change the video's length.
    assert d["start"] == pytest.approx(c["start"] + 1.5)
    assert c["out"] == {"kind": "dip", "duration": 0.25, "color": "#000000"}
    assert tl["duration"] == pytest.approx(d["start"] + 1.0)

    def level(k, x=W // 2):
        return _px(frames[k], x, H // 2)[1] / 255

    # Dissolve: the white shot's opacity ramps from 0 at its first frame.
    s = round(b["start"] * FPS)
    for k in range(s - 1, s + 13):
        ideal = min(1.0, max(0.0, (k - s) / 12))
        assert abs(level(k) - ideal) <= 0.035, (k, level(k), ideal)
    # Wipe: the black shot covers the frame from the left; its edge sits at (k - start) / 12 of the width.
    s = round(c["start"] * FPS)
    for k in range(s + 1, s + 12):
        row = [_px(frames[k], x, H // 2)[1] for x in range(W)]
        edge = next(x for x in range(W) if row[x] > 128)
        assert abs(edge - W * (k - s) / 12) <= 2, (k, edge)
    # Dip: the black shot is already black; the white shot fades up from black over 6 frames.
    s = round(d["start"] * FPS)
    for k in range(s, s + 8):
        ideal = min(1.0, (k - s) / 6)
        assert abs(level(k) - ideal) <= 0.035, (k, level(k), ideal)


async def test_dip_fades_out_and_back_in_and_text_fades_with_its_shot(media, tmp_path):
    body = (
        "    a = p.shot('a', 'white', src=(0, 1.0))\n"
        "    b = p.shot('b', 'white', src=(0, 1.0), transition=('dip', 0.5, '#000000'))\n"
        "    p.text('t', 'IIIIIIII', over=b, style='title', size=40, color='#FF0000', shadow=False, weight=900)\n"
    )
    tl, frames = await _render(media, tmp_path, body)
    t = _items(tl)["t"]
    assert (t["fade_in"], t["fade_out"]) == (0.25, 0.0)
    assert t["image"]["bbox"]["w"] > 20 and t["position"] == pytest.approx([0.5, 0.5], abs=0.02)

    def level(k):
        return _px(frames[k], 4, 4)[1] / 255

    for k in range(18, 30):  # out over a's last 6 frames, in over b's first 6
        ideal = 1 - (k - 18) / 6 if k < 24 else (k - 24) / 6
        assert abs(level(k) - ideal) <= 0.035, (k, level(k), ideal)

    # Over gray, red text at opacity a adds a * 255 to red minus green: summed over the words it
    # is proportional to the text's opacity.
    box = t["image"]["bbox"]

    def red(k):
        return sum(_px(frames[k], x, y)[0] - _px(frames[k], x, y)[1]
                   for x in range(int(box["x"]), int(box["x"] + box["w"]))
                   for y in range(int(box["y"]), int(box["y"] + box["h"])))

    full = red(40)
    assert full > 2000
    for k, ideal in ((24, 0.0), (26, 2 / 6), (27, 0.5), (29, 5 / 6), (30, 1.0)):
        assert abs(red(k) / full - ideal) <= 0.06, (k, red(k) / full, ideal)


async def test_a_box_of_another_shape_is_an_area_the_picture_keeps_its_shape_in(media, tmp_path):
    body = (
        "    a = p.shot('filled', 'quad', dur=0.5, box={'x': 0, 'y': 0, 'w': 64, 'h': 36})\n"
        "    p.layer('inset', 'quad', over=a, box={'x': 64, 'y': 36, 'w': 64, 'h': 36})\n"
    )
    tl, frames = await _render(media, tmp_path, body)
    it = _items(tl)
    filled, inset = it["filled"], it["inset"]
    # The square picture fills the 16:9 area: cut top and bottom, never stretched.
    assert filled["box"] == {"x": 0.0, "y": 0.0, "w": 64.0, "h": 36.0} == filled["area"]
    assert filled["crop"] == {"x": 0.0, "y": pytest.approx(0.21875), "w": 1.0, "h": pytest.approx(0.5625)}
    # A layer fits inside its area.
    assert inset["box"] == {"x": 78.0, "y": 36.0, "w": 36.0, "h": 36.0}
    assert inset["area"] == {"x": 64.0, "y": 36.0, "w": 64.0, "h": 36.0}
    f = frames[6]
    assert _px(f, 16, 4)[0] > 200 and _px(f, 48, 4)[1] > 200       # red | lime, from the band
    assert _px(f, 16, 32)[2] > 200 and min(_px(f, 48, 32)) > 200   # blue | white
    assert max(_px(f, 100, 20)) < 30                                # background outside the area
    assert max(_px(f, 70, 54)) < 30 and _px(f, 82, 40)[0] > 200      # the inset's bars, then red


async def test_non_square_pixels_and_crop_edges_land_where_the_player_puts_them(media, tmp_path):
    slots = await _slots(media)
    assert (slots["wide"]["takes"][0]["width"], slots["wide"]["takes"][0]["height"]) == (128, 72)
    body = (
        "    p.shot('wide', 'wide', dur=0.5, fit='fit')\n"
        "    p.shot('edge', 'edge', src=(0, 0.04), hold=True, dur=0.5,\n"
        "           crop={'x': 13 / 64, 'y': 0.25, 'w': 0.375, 'h': 0.5})\n"
    )
    tl, frames = await _render(media, tmp_path, body, slots=slots)
    assert _items(tl)["wide"]["box"] == {"x": 0.0, "y": 0.0, "w": 128.0, "h": 72.0}
    f = frames[6]
    assert _px(f, 3, 36)[0] > 200 and _px(f, 124, 36)[2] > 200   # no bars: the picture is 16:9
    assert _px(f, 60, 36)[0] > 200 and _px(f, 68, 36)[2] > 200   # the middle stays the middle
    # The crop starts at source column 13 and is scaled up by 128 / 24, so the red-blue edge at
    # source column 32 lands at 19 * 128 / 24 = 101.3 in every channel.
    row = [_px(frames[18], x, 36) for x in range(W)]
    red_edge = next(x for x in range(W) if row[x][0] < 128)
    blue_edge = next(x for x in range(W) if row[x][2] > 128)
    assert abs(red_edge - 101.3) <= 1.5 and abs(blue_edge - 101.3) <= 1.5


async def test_layers_play_at_normal_speed_and_hold_their_last_frame(media, tmp_path):
    body = (
        "    a = p.shot('bg', 'black', src=(0, 2.0))\n"
        "    p.layer('pip', 'n24', over=a, src=(1.0, 2.0), box={'x': 0, 'y': 0, 'w': 128, 'h': 72})\n"
    )
    tl, frames = await _render(media, tmp_path, body)
    pip = _items(tl)["pip"]
    assert pip["speed"] == 1.0 and pip["src_out"] == 2.0 and pip["freeze"] == 1.0
    got = [_number(f) for f in frames]
    assert got[:24] == list(range(24, 48)) and set(got[24:]) == {47}
    # Trimming the shot under it cuts the layer short; it does not speed it up.
    tl, frames = await _render(media, tmp_path, body, edits={"overrides": {"bg": {"out_delta": -1.5}}})
    pip = _items(tl)["pip"]
    assert pip["duration"] == 0.5 and pip["speed"] == 1.0 and pip["src_out"] == 1.5 and pip["freeze"] == 0.0
    assert [_number(f) for f in frames] == list(range(24, 36))


@pytest.mark.parametrize("fade", [0.3, 0.45, 0.6, 1.0])
async def test_a_fade_at_the_end_stays_dark_to_the_last_frame(media, tmp_path, fade):
    _, frames = await _render(media, tmp_path, f"    p.shot('a', 'white', src=(0, 1.0))\n    p.fade_out({fade})\n")
    levels = [_px(f, 4, 4)[1] for f in frames]
    assert levels[-1] < 80 and levels[-1] <= levels[-2] <= levels[-3], levels[-4:]
