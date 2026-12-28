"""The production program library, run through the real sandboxed runner."""

import textwrap

import pytest

from productions.runner import ProductionProgramError, merge_edits, run_program, summarize_timeline


def take(tid, media_id, *, duration=5.0, width=1280, height=720, fps=24.0, has_audio=True, marks=None,
         label=None):
    return {"id": tid, "media_id": media_id, "media_hash": f"hash{media_id}", "label": label or tid,
            "duration": duration, "width": width, "height": height, "fps": fps, "has_audio": has_audio,
            "marks": marks or {}}


def slots():
    return {
        "arrive": {"kind": "clip", "takes": [take("a1", 1), take("a2", 2, duration=8.0,
                                                                 marks={"door": 3.0})]},
        "stalls": {"kind": "clip", "takes": [take("s1", 3, duration=6.0)]},
        "lantern": {"kind": "clip", "takes": [take("l1", 4, width=720, height=1280)]},
        "poster": {"kind": "still", "takes": [take("p1", 5, duration=None, width=1000, height=1000,
                                                    fps=None, has_audio=False)]},
        "music": {"kind": "audio", "takes": [take("m1", 6, duration=60.0, width=None, height=None, fps=None)]},
    }


EXAMPLE = textwrap.dedent('''\
    @production(width=1280, height=720, fps=24, background="#000000")
    def build(p):
        pace = p.number("pace", 1.0, min=0.6, max=1.6, label="Pace")
        music_on = p.toggle("music", True, label="Music")

        p.card("title-card", dur=2.0 * pace, color="#0B0D11")
        p.text("title", "Night market", over=p.last, style="title")

        a = p.shot("arrive", "arrive")                       # the whole chosen take
        b = p.shot("stalls", "stalls", src=(0.5, 4.0), transition=("dissolve", 0.4))
        p.text("cap-stalls", "Every stall has a story", over=b, style="caption")
        c = p.shot("lantern", "lantern", dur=3.0, transition=("dip", 0.3, "#000000"))

        if music_on:
            p.audio("music", "music", at=0, src=(0, p.now), gain_db=-8, fade_in=0.5, fade_out=1.5)
''')


async def run(src=EXAMPLE, edits=None, slot_data=None):
    return await run_program(program_source=src, slots=slot_data or slots(), edits=edits)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


def program(body):
    return "@production(width=1280, height=720, fps=24)\ndef build(p):\n" + textwrap.indent(
        textwrap.dedent(body).strip("\n") + "\n", "    ")


async def test_example_lays_out_the_timeline():
    tl = await run()
    assert [t["id"] for t in tl["tracks"]] == ["text", "V2", "V1", "audio"]
    it = items(tl)
    assert it["title-card"]["kind"] == "card" and it["title-card"]["start"] == 0.0
    assert it["title"]["start"] == 0.0 and it["title"]["duration"] == 2.0
    assert it["arrive"]["start"] == 2.0 and it["arrive"]["duration"] == 5.0
    # A dissolve overlaps the incoming shot with the previous one by its length, in whole frames
    # (0.4 s is 9.6 frames at 24 fps, so 10).
    assert it["stalls"]["start"] == pytest.approx(7.0 - 10 / 24)
    assert it["stalls"]["transition"] == {"kind": "dissolve", "duration": round(10 / 24, 6)}
    assert it["stalls"]["src_in"] == 0.5 and it["stalls"]["src_out"] == 4.0
    assert it["cap-stalls"]["start"] == pytest.approx(it["stalls"]["start"] + 5 / 24)  # halfway through its dissolve
    assert it["cap-stalls"]["over"] == ["stalls"]
    # A dip fades the previous shot out over its first half and this one in over the second, so
    # nothing overlaps. Its length is an even number of frames (0.3 s is 7.2 frames, so 8).
    end_stalls = 7.0 - 10 / 24 + 3.5
    assert it["lantern"]["start"] == pytest.approx(end_stalls)
    assert it["lantern"]["transition"] == {"kind": "dip", "duration": round(8 / 24, 6), "color": "#000000"}
    assert it["stalls"]["out"] == {"kind": "dip", "duration": round(4 / 24, 6), "color": "#000000"}
    assert it["lantern"]["speed"] == pytest.approx(5.0 / 3.0, abs=1e-4)
    assert it["music"]["duration"] == pytest.approx(end_stalls + 3.0)
    assert tl["duration"] == pytest.approx(end_stalls + 3.0)
    assert tl["order"] == {"program": ["title-card", "arrive", "stalls", "lantern"], "hand": False}
    assert tl["removed"] == []
    assert (tl["width"], tl["height"], tl["fps"], tl["background"]) == (1280, 720, 24, "#000000")
    # Lines are the program lines that declared each item and knob.
    assert it["title-card"]["line"] == 6 and it["stalls"]["line"] == 10 and it["music"]["line"] == 15
    assert [(p["name"], p["line"]) for p in tl["params"]] == [("pace", 3), ("music", 4)]
    assert tl["slots"]["arrive"]["chosen"] == "a1" and tl["slots"]["arrive"]["used"] is True
    assert tl["orphans"] == [] and tl["warnings"] == []
    # A portrait clip filling a landscape frame keeps its shape: its crop is the middle band that
    # covers the frame, and its box is the frame.
    lantern = it["lantern"]
    assert lantern["box"] == {"x": 0.0, "y": 0.0, "w": 1280.0, "h": 720.0}
    assert lantern["area"] == {"x": 0.0, "y": 0.0, "w": 1280.0, "h": 720.0}
    assert lantern["crop"]["w"] == 1.0 and lantern["crop"]["h"] == pytest.approx(720 * 720 / 1280 / 1280, abs=1e-5)
    assert lantern["crop"]["y"] == pytest.approx((1 - lantern["crop"]["h"]) / 2, abs=1e-5)
    assert lantern["frame"] == {"mode": "fill", "zoom": 1.0, "x": 0.0, "y": 0.0}
    assert (lantern["media_width"], lantern["media_height"], lantern["freeze"]) == (720, 1280, 0.0)
    # Every start and duration is a whole number of frames.
    for item in it.values():
        for key in ("start", "duration"):
            assert abs(item[key] * 24 - round(item[key] * 24)) < 1e-4, (item["id"], key, item[key])
    assert it["lantern"]["media_id"] == 4 and it["lantern"]["media_hash"] == "hash4"


async def test_knob_edits_reshape_the_program():
    tl = await run(edits={"params": {"pace": 1.5, "music": False}})
    it = items(tl)
    assert it["title-card"]["duration"] == 3.0
    assert "music" not in it
    assert {p["name"]: p["value"] for p in tl["params"]} == {"pace": 1.5, "music": False}
    # Out of range clamps; the wrong type is set aside with a warning.
    tl = await run(edits={"params": {"pace": 9.0, "music": "yes"}})
    assert items(tl)["title-card"]["duration"] == pytest.approx(round(3.2 * 24) / 24)
    assert any("music" in w for w in tl["warnings"])


async def test_trim_reflows_everything_after():
    base = items(await run())
    tl = await run(edits={"overrides": {"arrive": {"in_delta": 0.5, "out_delta": -1.0}}})
    it = items(tl)
    assert it["arrive"]["src_in"] == 0.5 and it["arrive"]["src_out"] == 4.0
    assert it["arrive"]["duration"] == pytest.approx(3.5)
    assert it["arrive"]["edited"] == ["in_delta", "out_delta"]
    assert it["arrive"]["base"]["src_in"] == 0.0 and it["arrive"]["base"]["src_out"] == 5.0
    assert it["arrive"]["ov"] == {"in_delta": 0.5, "out_delta": -1.0}
    shift = base["stalls"]["start"] - it["stalls"]["start"]
    assert shift == pytest.approx(1.5)
    assert it["cap-stalls"]["start"] == pytest.approx(it["stalls"]["start"] + 5 / 24)  # halfway through its dissolve
    assert it["lantern"]["start"] == pytest.approx(base["lantern"]["start"] - 1.5)
    # The music was cut to p.now, which already saw the trim.
    assert it["music"]["duration"] == pytest.approx(base["music"]["duration"] - 1.5)


async def test_dur_delta_retimes_a_shot():
    it = items(await run(edits={"overrides": {"lantern": {"dur_delta": -1.0}}}))
    assert it["lantern"]["duration"] == 2.0
    assert it["lantern"]["speed"] == pytest.approx(2.5)
    assert it["lantern"]["edited"] == ["dur_delta"]
    assert it["lantern"]["base"]["duration"] == 3.0


async def test_take_choice_reshapes_what_follows():
    src = program('''
        t = p.take("arrive")
        a = p.shot("arrive", "arrive", src=(0, t.mark("door")) if "door" in t.marks else None)
        p.shot("stalls", "stalls", dur=2.0)
    ''')
    it = items(await run(src))
    assert it["arrive"]["take"] == "a1" and it["arrive"]["duration"] == 5.0
    assert it["stalls"]["start"] == 5.0
    tl = await run(src, edits={"takes": {"arrive": "a2"}})
    it = items(tl)
    assert it["arrive"]["take"] == "a2" and it["arrive"]["media_id"] == 2
    assert it["arrive"]["duration"] == 3.0
    assert it["stalls"]["start"] == 3.0
    assert tl["slots"]["arrive"]["chosen"] == "a2"
    # A chosen take that no longer exists falls back to the first, with a warning.
    tl = await run(src, edits={"takes": {"arrive": "gone"}})
    assert items(tl)["arrive"]["take"] == "a1"
    assert any("gone" in w for w in tl["warnings"])


async def test_crop_override_lives_only_with_its_take():
    rect = {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}
    src = program('''
        p.shot("arrive", "arrive")
    ''')
    edits = {"overrides": {"arrive": {"crop": {"take": "a1", "rect": rect}}}}
    it = items(await run(src, edits=edits))
    assert it["arrive"]["crop"] == rect and it["arrive"]["edited"] == ["crop"]
    assert it["arrive"]["box"] == {"x": 0.0, "y": 0.0, "w": 1280.0, "h": 720.0}
    edits["takes"] = {"arrive": "a2"}
    tl = await run(src, edits=edits)
    it = items(tl)
    assert it["arrive"]["crop"] == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert "crop" not in it["arrive"]["edited"]
    assert any("crop" in w for w in tl["warnings"])
    assert tl["orphans"] == []


async def test_transition_text_and_sound_overrides():
    edits = {"overrides": {
        "stalls": {"transition": {"kind": "wipe", "duration": 0.6}, "volume_db": -6.0, "mute": True},
        "lantern": {"transition": {"kind": "cut", "duration": 0}},
        "cap-stalls": {"text": "Every stall, a story"},
        "music": {"gain_db": -3.0, "in_delta": 1.0},
    }}
    it = items(await run(edits=edits))
    assert it["stalls"]["transition"] == {"kind": "wipe", "duration": 0.583333}  # 14 frames
    assert it["stalls"]["base"]["transition"] == {"kind": "dissolve", "duration": 0.4}
    assert it["stalls"]["volume_db"] == -6.0 and it["stalls"]["mute"] is True
    assert set(it["stalls"]["edited"]) == {"transition", "volume_db", "mute"}
    assert it["lantern"]["transition"]["kind"] == "cut" and it["stalls"].get("out") is None
    assert it["cap-stalls"]["text"] == "Every stall, a story"
    assert it["cap-stalls"]["base"]["text"] == "Every stall has a story"
    assert it["music"]["gain_db"] == -3.0 and it["music"]["src_in"] == 1.0
    assert it["music"]["start"] == 1.0  # trimming the head keeps the sound in place
    assert set(it["music"]["edited"]) == {"gain_db", "in_delta"}


async def test_orphans_and_keys_that_do_not_apply():
    edits = {"overrides": {"old-shot": {"dur_delta": 1.0}, "title-card": {"crop": {"take": "x", "rect": {}}}}}
    tl = await run(edits=edits)
    assert tl["orphans"] == [{"id": "old-shot", "keys": ["dur_delta"]}]
    assert any("title-card" in w and "crop" in w for w in tl["warnings"])


async def test_duplicate_ids_report_both_lines():
    src = program('''
        p.shot("a", "arrive")
        p.shot("a", "stalls")
    ''')
    with pytest.raises(ProductionProgramError) as e:
        await run(src)
    assert e.value.line == 4
    assert "line 3" in e.value.message and "'a'" in e.value.message


async def test_error_line_is_the_call_in_build_not_the_helper():
    src = textwrap.dedent('''\
        def helper(p, name):
            return p.shot(name, "nowhere")

        @production(width=1280, height=720, fps=24)
        def build(p):
            p.shot("a", "arrive")
            helper(p, "b")
    ''')
    with pytest.raises(ProductionProgramError) as e:
        await run(src)
    assert e.value.line == 7
    assert e.value.error_type == "ProgramError"
    assert "nowhere" in e.value.message and "arrive" in e.value.message  # names the slots there are

    # Items declared through a helper carry the call site too.
    ok = src.replace('"nowhere"', '"stalls"')
    assert items(await run(ok))["b"]["line"] == 7

    # A plain Python error inside a helper also reports the build line, and says where it broke.
    boom = textwrap.dedent('''\
        def helper(p):
            return 1 / 0

        @production(width=1280, height=720, fps=24)
        def build(p):
            helper(p)
    ''')
    with pytest.raises(ProductionProgramError) as e:
        await run(boom)
    assert e.value.line == 6 and e.value.error_type == "ZeroDivisionError"
    assert "line 2" in e.value.message


@pytest.mark.parametrize("body, needle", [
    ('p.shot("a", "poster")', "needs dur="),
    ('p.shot("a", "arrive", src=(1.0, 1.01))', "less than one frame"),
    ('p.shot("a", "arrive", src=(9, 10))', "only 5s long"),
    ('p.shot("a", "music")', "holds sound"),
    ('p.shot("a", "arrive", transition=("spin", 1))', "dissolve"),
    ('p.shot("a", "arrive", crop={"x": 0.5, "y": 0, "w": 0.8, "h": 1})', "inside 0..1"),
    ('p.text("t", "hi")', "over="),
    ('p.text("t", "hi", at=0, dur=1, font="Nope")', "LiberationSans-Bold"),
    ('p.card("c", dur=1, color="red")', "#1A2B3C"),
    ('p.take("arrive").mark("nope")', "has no mark"),
    ('p.audio("m", "poster", at=0)', "no sound"),
    ('p.layer("l", "poster", over=None)', "must be an item"),
])
async def test_argument_errors_say_what_is_wrong(body, needle):
    with pytest.raises(ProductionProgramError) as e:
        await run(program(body))
    assert needle in e.value.message
    assert e.value.line == 3


async def test_cards_layers_text_and_fit():
    src = program('''
        c = p.card("open", dur=1.0, color="#123")
        s = p.shot("still", "poster", dur=2.0, fit="fit", transition=("dissolve", 0.5))
        t = p.shot("arrive", "arrive", src=(1, 3), transition=("wipe", 0.5))
        p.layer("pip", "lantern", over=[s, t], src=(0, 2), box={"x": 10, "y": 20, "w": 90, "h": 160},
                opacity=0.5)
        p.layer("held", "arrive", over=t, hold=True, src=(2.5, 3))
        p.text("label", "Day one", at=0.5, dur=2.0, style="label")
        assert p.last.id == "arrive" and p.now == t.end
    ''')
    tl = await run(src)
    it = items(tl)
    assert it["open"]["color"] == "#112233"
    assert it["still"]["kind"] == "still" and it["still"]["hold"] is True and it["still"]["speed"] == 0.0
    # A square still fitted into 1280x720 is letterboxed, centered.
    assert it["still"]["box"] == {"x": 280.0, "y": 0.0, "w": 720.0, "h": 720.0}
    assert it["still"]["start"] == 0.5
    pip = it["pip"]
    assert pip["track"] == "V2" and pip["follows"] == "still" and pip["over"] == ["still", "arrive"]
    assert pip["start"] == 0.5 and pip["duration"] == pytest.approx(it["arrive"]["start"] + 2.0 - 0.5)
    # A layer plays at normal speed and holds its last frame when its clip is shorter.
    assert pip["speed"] == 1.0 and pip["src_out"] == 2.0
    assert pip["freeze"] == pytest.approx(pip["duration"] - 2.0)
    assert pip["opacity"] == 0.5 and pip["box"] == {"x": 10.0, "y": 20.0, "w": 90.0, "h": 160.0}
    assert pip["mute"] is True  # layers are silent unless a hand edit turns them on
    held = it["held"]
    assert held["hold"] and held["speed"] == 0.0 and held["src_in"] == 2.5 and held["src_out"] == 2.5
    assert it["label"]["over"] == [] and it["label"]["font_size"] == round(0.036 * 720)
    assert it["label"]["size"] == 1.0
    assert it["arrive"]["transition"]["kind"] == "wipe"
    assert tl["duration"] == pytest.approx(it["arrive"]["start"] + 2.0)


async def test_transition_is_shortened_to_fit_and_warns():
    src = program('''
        p.shot("a", "arrive", src=(0, 1))
        p.shot("b", "stalls", transition=("dissolve", 3.0))
    ''')
    tl = await run(src)
    assert items(tl)["b"]["transition"] == {"kind": "dissolve", "duration": 0.791667, "asked": 3.0}  # 19 frames
    assert any("shortened" in w for w in tl["warnings"])


async def test_choice_and_subset_knobs():
    src = program('''
        look = p.choice("look", "warm", options=[("warm", "Warm"), ("cool", "Cool")], label="Look")
        order = p.subset("order", ["arrive", "stalls"], options=[("arrive", "Arrive"), ("stalls", "Stalls"),
                         ("lantern", "Lantern")])
        for name in order:
            p.shot(name, name, dur=1.0)
        p.card("tint", dur=1.0, color="#FF8800" if look == "warm" else "#0088FF")
    ''')
    tl = await run(src, edits={"params": {"look": "cool", "order": ["lantern", "arrive"]}})
    v1 = [i["id"] for i in tl["tracks"][2]["items"]]
    assert v1 == ["lantern", "arrive", "tint"]
    assert items(tl)["tint"]["color"] == "#0088FF"
    knob = next(p for p in tl["params"] if p["name"] == "look")
    assert knob["options"] == [{"value": "warm", "label": "Warm"}, {"value": "cool", "label": "Cool"}]
    tl = await run(src, edits={"params": {"look": "neon"}})
    assert items(tl)["tint"]["color"] == "#FF8800"
    assert any("look" in w for w in tl["warnings"])


async def test_audio_envelope_and_audio_from_a_clip():
    src = program('''
        a = p.shot("a", "arrive")
        p.audio("bed", "music", at=0.5, src=(10, 14), gain_db=-6, fade_in=0.5, fade_out=9,
                envelope=[(2, 0), (1, -3)])
        p.audio("room", "stalls", at=0, src=(0, 2))
    ''')
    it = items(await run(src))
    bed = it["bed"]
    assert bed["start"] == 0.5 and bed["duration"] == 4.0 and bed["src_in"] == 10.0
    assert bed["envelope"] == [{"t": 1.0, "db": -3.0}, {"t": 2.0, "db": 0.0}]
    assert bed["fade_out"] == 4.0  # clamped to the item
    assert it["room"]["take"] == "s1"


async def test_restricted_builtins_and_math():
    src = program('''
        p.card("c", dur=round(math.sqrt(4), 1), color="#000000")
        print("hello", 1)
    ''')
    tl = await run(src)
    assert items(tl)["c"]["duration"] == 2.0
    assert tl["log"] == ["hello 1"]
    with pytest.raises(ProductionProgramError) as e:
        await run(program('open("/etc/hosts")'))
    assert e.value.line == 3


def test_merge_edits():
    saved = {"overrides": {"a": {"in_delta": 0.5, "mute": True}, "b": {"text": "x"}},
             "takes": {"s": "t1", "u": "t9"}, "params": {"pace": 1.2}}
    draft = {"overrides": {"a": {"mute": None, "dur_delta": 1.0}, "b": None, "c": {"gain_db": -3}},
             "takes": {"s": "t2", "u": None}, "params": {"pace": None, "music": False}}
    assert merge_edits(saved, draft) == {
        "overrides": {"a": {"in_delta": 0.5, "dur_delta": 1.0}, "c": {"gain_db": -3}},
        "takes": {"s": "t2"},
        "params": {"music": False},
    }
    assert merge_edits(None, None) == {"overrides": {}, "takes": {}, "params": {}}
    # Removing every key of an item drops the item; inputs are not mutated.
    assert merge_edits(saved, {"overrides": {"b": {"text": None}}})["overrides"] == {
        "a": {"in_delta": 0.5, "mute": True}}
    assert saved["overrides"]["b"] == {"text": "x"}


async def test_summary_is_compact():
    tl = await run(edits={"overrides": {"gone": {"dur_delta": 1}}})
    s = summarize_timeline(tl)
    assert s["duration"] == pytest.approx(13.08) and s["size"] == [1280, 720] and s["fps"] == 24
    rows = {r["id"]: r for r in s["items"]}
    assert rows["stalls"]["transition"] == "dissolve 0.42s"
    assert rows["stalls"]["src"] == [0.5, 4.0] and rows["stalls"]["take"] == "s1"
    assert rows["cap-stalls"]["text"] == "Every stall has a story"
    assert [k["name"] for k in s["knobs"]] == ["pace", "music"]
    assert s["orphans"] == [{"id": "gone", "keys": ["dur_delta"]}]
    assert "program_source" not in s
