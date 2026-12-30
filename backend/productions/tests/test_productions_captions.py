"""Captions put in by hand: they show what a voice says, or somebody in a shot, wherever that ends up."""

import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from productions import frames, graphics, looks
from productions.render import render_timeline
from productions.runner import run_program

from productions.tests.test_productions_elements import HEARD, items, store  # noqa: F401  (fixture)

WORDS = [w for w, _, _ in HEARD]


def program(body, size=(640, 360)):
    lines = "\n".join("    " + line for line in body.strip().splitlines())
    return f"@production(width={size[0]}, height={size[1]}, fps=24)\ndef build(p):\n{lines}\n"


def take(id="t1", media=9, kind="audio", **more):
    shown = {"width": 320, "height": 180, "fps": 24} if kind == "clip" else {}
    return {"id": id, "kind": kind, "media_id": media, "media_hash": f"h{media}", "label": id, "marks": {}, "duration": 6.0,
            "has_audio": True, **shown, **more}


def slots(*line, shot=None):
    return {"line": {"kind": "audio", "takes": list(line) or [take(words=HEARD)]},
            "talk": {"kind": "clip", "takes": [shot or take(media=20, kind="clip", words=HEARD)]}}


BODY = 'a = p.card("a", dur=8)\nb = p.shot("b", "talk")\np.audio("vo", "line", at=1.0)'
VOICE = {"added": {"caps": {"kind": "captions", "voice": "vo"}}}
SHOT = {"added": {"caps": {"kind": "captions", "voice": "b"}}}


async def run(edits, body=BODY, given=None, size=(640, 360)):
    return await run_program(program_source=program(body, size), slots=given or slots(), edits=edits)


def said(tl, id="caps"):
    """(word, the second of the video it is picked out at)."""
    c = items(tl)[id]
    return [(w, round(c["start"] + t, 3)) for w, t in zip(c["element"]["words"], c["element"]["times"])]


async def test_a_line_is_captioned_as_it_is_heard_and_starts_out_like_the_programs():
    tl = await run(VOICE, body=BODY + '\np.captions("own", p.audio("vo2", "line", at=9.0))')
    it = items(tl)
    caps, own = it["caps"], it["own"]
    assert said(tl) == [(w, pytest.approx(1.0 + a, abs=0.002)) for w, a, _ in HEARD]
    assert caps["voice"] == "vo" and own["voice"] == "vo2" and caps["added"]
    assert {k: caps[k] for k in ("look", "look_style", "font_size", "placed")} == {k: own[k] for k in ("look", "look_style", "font_size", "placed")}
    for k in ("group", "mode", "accent", "at"):
        assert caps["element"][k] == own["element"][k], k
    # They are there from the first word to a little after the last.
    assert caps["start"] == pytest.approx(1.42, abs=1 / 24) and caps["start"] + caps["duration"] == pytest.approx(1.0 + 3.8 + 0.4, abs=1 / 24)
    assert not tl["warnings"] and "unheard" not in tl


async def test_they_stay_with_the_voice():
    for change, first, words in (
        ({"overrides": {"vo": {"shift": 2.0}}}, 3.42, WORDS),
        ({"overrides": {"a": {"dur_delta": 1.0}, "vo": {"on": {"shot": "a", "offset": 1.0}}}}, 1.42, WORDS),
        ({"overrides": {"vo": {"in_delta": 1.5}}}, 3.0, WORDS[2:]),
        ({"overrides": {"vo": {"out_delta": -3.0}}}, 1.42, WORDS[:-2]),
        ({"order": ["b", "a"]}, 7.42, WORDS),
    ):
        tl = await run({**VOICE, **change})
        got = said(tl)
        assert got[0] == (words[0], pytest.approx(first, abs=0.05)), change
        assert [w for w, _ in got] == words, change
    # Another take says something else, at other times; one nobody speaks in has none.
    other = take("t2", 11, words=[["Hello", 0.5, 0.9], ["there.", 1.0, 1.4]])
    given = slots(take(words=HEARD), other, take("t3", 12, quiet=True))
    assert said(await run({**VOICE, "takes": {"line": "t2"}}, given=given)) == [("Hello", 1.5), ("there.", 2.0)]
    tl = await run({**VOICE, "takes": {"line": "t3"}}, given=given)
    assert "caps" not in items(tl) and "unheard" not in tl and not tl["orphans"]
    # Taken out, the voice takes them along, and brings them back.
    tl = await run({**VOICE, "overrides": {"vo": {"hidden": True}}})
    assert "caps" not in items(tl) and [r["id"] for r in tl["removed"]] == ["vo"]


async def test_somebody_talking_in_a_shot():
    assert said(await run(SHOT))[:2] == [("Every", pytest.approx(8.42, abs=0.002)), ("stall", pytest.approx(8.7, abs=0.002))]
    # Faster, from later on in the clip, and before the other shot.
    tl = await run({**SHOT, "overrides": {"b": {"speed": 2.0, "in_delta": 1.9, "trim_take": "t1"}}, "order": ["b", "a"]})
    got = said(tl)
    assert [w for w, _ in got] == WORDS[2:]
    assert [t for _, t in got] == pytest.approx([(a - 1.9) / 2 for _, a, _ in HEARD[2:]], abs=0.03)
    assert items(tl)["caps"]["start"] < 0.1
    for quiet in (take(media=20, kind="clip", words=HEARD, effect=True), {**take(media=20, kind="clip"), "has_audio": False}):
        tl = await run(SHOT, given=slots(shot=quiet))
        assert "caps" not in items(tl) and "unheard" not in tl


async def test_somebody_talking_in_a_picture_on_top():
    body = 'a = p.card("a", dur=8)\nb = p.shot("b", "talk")\np.layer("pip", "talk", over=a, box={"x": 0, "y": 0, "w": 160, "h": 90})'
    mine = {"added": {"caps": {"kind": "captions", "voice": "pip"}}}
    tl = await run({**mine, "overrides": {"pip": {"mute": False, "from_delta": 1.0}}}, body=body)
    pip = items(tl)["pip"]
    # The part of the clip that plays starts with it, however late it comes.
    assert said(tl)[0] == ("Every", pytest.approx(pip["start"] + (0.42 - pip["src_in"]) / (pip.get("speed") or 1), abs=0.002))


async def test_words_nobody_has_listened_to_yet_come_later(store):  # noqa: F811
    tl = await run(SHOT, given=slots(shot=take(media=20, kind="clip")))
    caps = items(tl)["caps"]
    assert caps["element"]["words"] == [] and tl["unheard"] == [20] and not tl["warnings"]
    assert (caps["start"], caps["duration"]) == (items(tl)["b"]["start"], items(tl)["b"]["duration"])
    frames.plan_timeline(tl)
    # A voice made from words shows them meanwhile, spread over its speech.
    made = take(said=" ".join(WORDS))
    tl = await run(VOICE, given=slots(made))
    assert [w for w, _ in said(tl)] == WORDS and tl["unheard"] == [9]
    # What the program made of that stays as it was once they are heard; what is added by hand is right.
    both = BODY + '\np.captions("own", p.audio("vo2", "line", at=9.0))'
    before = items(await run(VOICE, body=both, given=slots(made)))["own"]["element"]
    tl = await run(VOICE, body=both, given=slots({**made, "heard_since": HEARD}))
    assert items(tl)["own"]["element"] == before and "unheard" not in tl
    assert said(tl)[0] == ("Every", pytest.approx(1.42, abs=0.002))


async def test_changed_by_hand_like_other_words():
    hand = {"position": [0.5, 0.2], "size": 1.5, "look": "pill", "style": {"fill": "#00FF00"}, "element": {"group": 2, "mode": "color"},
            "in_delta": 0.5, "out_delta": -0.5}
    tl = await run({**VOICE, "overrides": {"caps": hand}})
    caps, plain = items(tl)["caps"], items(await run(VOICE))["caps"]
    assert caps["element"]["at"] == [0.5, 0.2] and caps["element"]["group"] == 2 and caps["element"]["mode"] == "color"
    assert caps["look"] == "pill" and caps["look_style"]["fill"] == "#00FF00" and caps["font_size"] == pytest.approx(plain["font_size"] * 1.5, abs=1)
    # Its ends pulled in, the words are still picked out as they are said.
    assert caps["start"] == pytest.approx(plain["start"] + 0.5, abs=1e-3) and caps["duration"] == pytest.approx(plain["duration"] - 1.0, abs=1e-3)
    assert [t for _, t in said(tl)] == pytest.approx([1.0 + a for _, a, _ in HEARD], abs=0.002)
    assert not tl["warnings"]
    assert "caps" not in items(await run({**VOICE, "overrides": {"caps": {"hidden": True}}}))


async def test_they_never_make_the_video_longer():
    body = 'a = p.card("a", dur=2)\np.audio("vo", "line", at=0.0)'
    tl = await run(VOICE, body=body)
    assert tl["duration"] == 2.0 and items(tl)["caps"]["start"] + items(tl)["caps"]["duration"] == 2.0
    late = await run({**VOICE, "overrides": {"vo": {"shift": 1.9}}}, body=body)
    assert late["duration"] == 2.0 and "caps" not in items(late)


async def test_the_last_words_of_one_make_room_for_the_next():
    body = 'a = p.card("a", dur=12)\np.audio("vo", "line", at=0.0)\np.audio("vo2", "line", at=3.5)'
    it = items(await run({"added": {**VOICE["added"], "caps2": {"kind": "captions", "voice": "vo2"}}}, body=body))
    assert it["caps"]["start"] + it["caps"]["duration"] == pytest.approx(it["caps2"]["start"], abs=1e-3)


async def test_two_who_speak_at_once_are_not_written_over_each_other(store):  # noqa: F811
    body = 'a = p.card("a", dur=12)\np.audio("vo", "line", at=0.0)\np.audio("vo2", "line", at=1.5)\np.audio("vo3", "line", at=7.0)'
    three = {"added": {f"c{n}": {"kind": "captions", "voice": v} for n, v in enumerate(("vo", "vo2", "vo3"))}}
    tl = await run(three, body=body)
    frames.plan_timeline(tl)
    c0, c1, c2 = (items(tl)[f"c{n}"] for n in range(3))
    box = lambda c: c["image"]["bbox"]
    assert box(c1)["y"] + box(c1)["h"] <= box(c0)["y"] and c0["element"]["at"] == c2["element"]["at"] == [0.5, 0.86]
    # Nobody is cut off while still speaking.
    assert c0["start"] + c0["duration"] >= 3.8
    # Large ones, and ones that take two lines, make as much room as they need.
    for hand, size in (({"c0": {"size": 2.5}}, (640, 360)), ({"c1": {"size": 2.0}}, (640, 360)), ({"c0": {"element": {"group": 7}}}, (360, 640))):
        tl = await run({**three, "overrides": hand}, body=body, size=size)
        frames.plan_timeline(tl)
        low, high = box(items(tl)["c0"]), box(items(tl)["c1"])
        assert high["y"] + high["h"] <= low["y"] + 1, (hand, low, high)
    # So do wide letters on a box, in lines that break early.
    talk = [["You", 0.2, 0.4], ["know", 0.5, 0.7], ["what", 0.8, 1.0], ["happened", 1.1, 1.6], ["yesterday", 1.7, 2.3], ["afternoon", 2.4, 3.8]]
    for look in looks.LOOKS:
        for group, big in ((5, 1.5), (4, 1.0), (2, 2.0)):
            hand = {"look": look, "size": big, "element": {"group": group}}
            tl = await run({**three, "overrides": {"c0": hand, "c1": hand}}, body=body, given=slots(take(words=talk)), size=(360, 640))
            frames.plan_timeline(tl)
            low, high = items(tl)["c0"], items(tl)["c1"]
            pad = 2 * graphics._box_pad(low["look_style"], low["font_size"])[1]
            assert box(high)["y"] + box(high)["h"] + pad <= box(low)["y"] + 1, (look, group, big)
    # Those a program made stay, also over each other; the ones put in by hand go above them.
    own = 'a = p.card("a", dur=12)\nx = p.audio("vo", "line", at=0.0)\ny = p.audio("vo2", "line", at=1.5)\np.audio("vo3", "line", at=2.0)\np.captions("p1", x)\np.captions("p2", y)'
    it = items(await run({"added": {"mine": {"kind": "captions", "voice": "vo3"}}}, body=own))
    assert it["p1"]["element"]["at"] == it["p2"]["element"]["at"] == [0.5, 0.86] and it["mine"]["element"]["at"][1] < 0.8
    # Put somewhere by hand they are there, and the other is where it would be alone.
    tl = await run({**three, "overrides": {"c0": {"position": [0.5, 0.2]}}}, body=body)
    assert items(tl)["c0"]["element"]["at"] == [0.5, 0.2] and items(tl)["c1"]["element"]["at"] == [0.5, 0.86]


async def test_what_it_followed_is_gone():
    tl = await run({"added": {"caps": {"kind": "captions", "voice": "nobody"}, "more": {"kind": "captions", "voice": "a"}}})
    assert not {"caps", "more"} & set(items(tl)) and not tl["warnings"]
    # On a sound that was put in by hand as well, whichever is written first.
    added = {"caps": {"kind": "captions", "voice": "new"}, "new": {"kind": "audio", "slot": "line", "at": 2.0, "label": "A line"}}
    assert said(await run({"added": added}))[0] == ("Every", pytest.approx(2.42, abs=0.002))


async def test_a_word_is_picked_out_in_the_frame_it_starts_in(store):  # noqa: F811
    words = [[f"w{k}", k / 24, (k + 1) / 24] for k in range(5, 60, 5)]
    for shift in (0.0, 1 / 24, 7 / 24, 1.0):
        tl = await run({**VOICE, "overrides": {"vo": {"shift": shift}}}, given=slots(take(words=words)))
        caps = items(tl)["caps"]
        frames.plan_timeline(tl)
        assert [round(a * 24) for a in caps["frames"]["at"]] == [k - 5 for k in range(5, 60, 5)], shift


def test_a_pause_empties_the_screen_and_starts_a_new_group():
    el = {"type": "captions", "group": 4, "words": ["One", "two.", "And", "on", "it", "goes", "again"],
          "times": [0.0, 0.4, 3.0, 3.3, 3.6, 3.9, 4.2], "ends": [0.3, 0.8, 3.2, 3.5, 3.8, 4.1, 4.5]}
    shown = lambda t: el["words"][slice(*graphics.caption_page(el, graphics.caption_word(el, t)))]
    assert shown(0.1) == ["One", "two."] and shown(1.1) == ["One", "two."]
    assert shown(1.5) == [] and shown(2.9) == []
    assert shown(3.0) == ["And", "on", "it", "goes"] and shown(4.3) == ["again"] and shown(9.0) == ["again"]
    # There before they are said, none of them is picked out.
    assert graphics.caption_word({**el, "times": [t + 1 for t in el["times"]], "ends": [t + 1 for t in el["ends"]]}, 0.5) is None
    # Those of a program go on as they always have.
    old = {k: v for k, v in el.items() if k != "ends"}
    assert old["words"][slice(*graphics.caption_page(old, graphics.caption_word(old, 2.0)))] == ["One", "two.", "And", "on"]


def test_only_the_word_being_said_is_picked_out():
    assert graphics._emphasis_spans("a cat and a hat", [{"words": "a", "nth": 3}]) == [(10, 11, 0)]
    st, _ = looks.style_of("bold_condensed", {}, {}, what="it")
    el = {"type": "captions", "words": ["go", "go", "now"], "times": [0, 1, 2], "group": 4, "mode": "highlight", "accent": "#FFD84D", "at": [0.5, 0.86]}

    def picked(el):
        spec = {"kind": "graphic", "element": el, "style": st, "font_size": 24, "anim": {"word": 1}}
        texts, _ = graphics._worded_layout(spec, 640, 360)
        return [r["text"].strip() for ln in texts[0][2]["lines"] for r in ln["runs"] if r["emphasis"] is not None]

    assert picked({**el, "ends": [0.5, 1.5, 2.5]}) == ["GO"]
    assert picked(el) == ["GO", "GO"]  # a program's look as they always have


ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


@ffmpeg
@pytest.mark.parametrize("size", [(640, 360), (360, 640)])
async def test_the_export_has_them_as_they_are_shown(store, tmp_path, size):  # noqa: F811
    W, H = size
    sound = tmp_path / "voice.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=6", str(sound)], check=True)
    tl = await run({**VOICE, "overrides": {"caps": {"size": 1.2, "element": {"group": 3}}}},
                   body='a = p.card("a", dur=5, color="#204060")\np.audio("vo", "line", at=0.2)', size=size)
    caps = items(tl)["caps"]
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={9: sound}, out_path=out)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    got = np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3).astype(float)
    bg = np.array([0x20, 0x40, 0x60], float)
    luma = np.array([0.299, 0.587, 0.114])
    fr = caps["frames"]
    assert fr["rect"]["x"] >= 0 and fr["rect"]["x"] + fr["rect"]["w"] <= W
    seen = set()
    for word, at in [(None, 0.3), *said(tl)]:
        k = round((at + 0.05) * 24)
        want = np.broadcast_to(bg, (H, W, 3)).copy()
        rel = k / 24 - caps["start"]
        if rel >= 0:
            key = fr["full"][frames._frame_at(fr, rel)]
            seen.add(key)
            im = np.asarray(Image.open(store.store.path(key)).convert("RGBA")).astype(float)
            a, r = im[..., 3:4] / 255, fr["rect"]
            sl = (slice(r["y"], r["y"] + r["h"]), slice(r["x"], r["x"] + r["w"]))
            want[sl] = im[..., :3] * a + want[sl] * (1 - a)
            assert (a > 0.5).sum() > 200
        diff = np.abs(got[k] @ luma - want @ luma)
        assert diff.mean() < 1.5, (word, k, diff.mean())
    assert len(seen) == len(HEARD)  # another picture for each word
