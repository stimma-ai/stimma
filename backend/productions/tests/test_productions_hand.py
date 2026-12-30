"""Hand edits over the program: framing, speed, freeze, takes, text, sound, removal and order."""

import textwrap

import pytest

from productions.program import RULES
from productions.runner import ProductionProgramError, merge_edits, run_program, summarize_timeline
from productions.sdk import format_summary


def take(tid, media_id, *, duration=5.0, width=1280, height=720, fps=24.0, has_audio=True):
    return {"id": tid, "media_id": media_id, "media_hash": f"h{media_id}", "label": tid, "duration": duration,
            "width": width, "height": height, "fps": fps, "has_audio": has_audio, "marks": {}}


SLOTS = {
    # Two takes of a different length and shape.
    "a": {"kind": "clip", "takes": [take("a1", 1), take("a2", 2, duration=2.0, width=720, height=1280)]},
    "b": {"kind": "clip", "takes": [take("b1", 3)]},
    "c": {"kind": "clip", "takes": [take("c1", 4)]},
    "sq": {"kind": "still", "takes": [take("s1", 5, duration=None, width=1000, height=1000, fps=None,
                                           has_audio=False)]},
    "m": {"kind": "audio", "takes": [take("m1", 6, duration=60.0, width=None, height=None, fps=None)]},
}

PROGRAM = textwrap.dedent('''\
    @production(width=1280, height=720, fps=24)
    def build(p):
        a = p.shot("a", "a", src=(0, 2))
        p.layer("pip", "b", over=a, box={"x": 0, "y": 0, "w": 320, "h": 180})
        b = p.shot("b", "b", src=(0, 2), transition=("dissolve", 0.5))
        p.text("tb", "B", over=b)
        c = p.shot("c", "c", src=(0, 2), transition=("dip", 0.5))
        p.text("tbc", "BC", over=[b, c])
        p.text("cap", "inside c", at=c.start + 0.5, dur=1)
        p.audio("music", "m", at=0, src=(0, p.now), fade_out=1)
''')


async def run(edits=None, src=PROGRAM, rules=None, slots=SLOTS):
    return await run_program(program_source=src, slots=slots, edits=edits, rules=rules)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


def main_ids(tl):
    return [i["id"] for i in next(t for t in tl["tracks"] if t["id"] == "V1")["items"]]


def program(body):
    return "@production(width=1280, height=720, fps=24)\ndef build(p):\n" + textwrap.indent(
        textwrap.dedent(body).strip("\n") + "\n", "    ")


# ---- framing --------------------------------------------------------------------------------

async def test_frame_resolves_against_the_chosen_take_and_the_area():
    src = program('p.shot("a", "a", src=(0, 1), box={"x": 100, "y": 100, "w": 400, "h": 400})')
    it = items(await run(src=src))["a"]
    # A 16:9 picture filling a square area: its sides are cut, its box is the area.
    assert it["area"] == it["box"] == {"x": 100.0, "y": 100.0, "w": 400.0, "h": 400.0}
    assert it["crop"]["w"] == pytest.approx(0.5625) and it["crop"]["x"] == pytest.approx(0.21875)
    assert it["frame"] == {"mode": "fill", "zoom": 1.0, "x": 0.0, "y": 0.0}
    assert it["source_crop"] == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}

    frame = {"mode": "fill", "zoom": 2, "x": 1, "y": -1}
    for chosen in ("a1", "a2"):
        tl = await run({"takes": {"a": chosen}, "overrides": {"a": {"frame": frame}}}, src=src)
        it = items(tl)["a"]
        assert it["frame"] == {"mode": "fill", "zoom": 2.0, "x": 1.0, "y": -1.0}
        assert it["edited"] == ["frame"] and it["box"] == it["area"]
        # The same values give the same picture whatever the take: the right edge and the top.
        assert it["crop"]["x"] + it["crop"]["w"] == pytest.approx(1.0) and it["crop"]["y"] == 0.0
        cw, ch = it["crop"]["w"] * it["media_width"], it["crop"]["h"] * it["media_height"]
        assert cw / ch == pytest.approx(1.0, abs=1e-3)
        assert tl["warnings"] == []

    # Fit: the whole picture inside the area, its shape kept.
    it = items(await run({"overrides": {"a": {"frame": {"mode": "fit"}}}}, src=src))["a"]
    assert it["box"] == {"x": 100.0, "y": 187.5, "w": 400.0, "h": 225.0} and it["crop"]["w"] == 1.0
    # Out-of-range values are clamped, junk is set aside with a warning.
    tl = await run({"overrides": {"a": {"frame": {"zoom": 99, "x": "left", "mode": "stretch"}}}}, src=src)
    assert items(tl)["a"]["frame"] == {"mode": "fill", "zoom": 8.0, "x": 0.0, "y": 0.0}
    assert sum("framing" in w for w in tl["warnings"]) == 2


async def test_a_still_shot_and_a_layer_take_frame_but_cards_do_not():
    src = program('''
        s = p.shot("s", "sq", dur=1.0)
        p.layer("l", "sq", over=s, box={"x": 0, "y": 0, "w": 640, "h": 360})
        p.card("k", dur=1.0)
    ''')
    tl = await run({"overrides": {"l": {"frame": {"mode": "fill"}}, "k": {"frame": {"zoom": 2}}}}, src=src)
    it = items(tl)
    assert it["s"]["box"] == {"x": 0.0, "y": 0.0, "w": 1280.0, "h": 720.0}
    assert it["l"]["box"] == {"x": 0.0, "y": 0.0, "w": 640.0, "h": 360.0} and it["l"]["frame"]["mode"] == "fill"
    assert any("'k'" in w and "frame" in w for w in tl["warnings"])


# ---- trims, takes, speed, freeze ----------------------------------------------------------------

async def test_trims_belong_to_their_take():
    ov = {"in_delta": 0.5, "out_delta": 1.0, "freeze": 1.0, "trim_take": "a1"}
    it = items(await run({"overrides": {"a": ov}}))["a"]
    assert (it["src_in"], it["src_out"], it["freeze"]) == (0.5, 3.0, 1.0)
    assert it["duration"] == 3.5 and set(it["edited"]) == {"in_delta", "out_delta", "freeze"}
    # Another take plays from its own start, for as long as the shot was made (or as it lasts).
    tl = await run({"overrides": {"a": ov}, "takes": {"a": "a2"}})
    it = items(tl)["a"]
    assert (it["src_in"], it["src_out"], it["freeze"], it["duration"]) == (0.0, 2.0, 0.0, 2.0)
    assert tl["orphans"] == [] and tl["warnings"] == (await run({"takes": {"a": "a2"}}))["warnings"]
    shorter = {"in_delta": 0.5, "out_delta": -0.5, "trim_take": "a1"}
    it = items(await run({"overrides": {"a": shorter}, "takes": {"a": "a2"}}))["a"]
    assert (it["src_in"], it["src_out"], it["duration"], it["edited"]) == (0.0, 1.0, 1.0, ["out_delta"])
    # Without trim_take a trim applies to any take.
    it = items(await run({"overrides": {"a": {"in_delta": 0.5}}, "takes": {"a": "a2"}}))["a"]
    assert it["src_in"] == 0.5


async def test_speed_and_freeze_by_hand():
    tl = await run({"overrides": {"b": {"speed": 2.0, "freeze": 0.75}}})
    b = items(tl)["b"]
    assert b["speed"] == 2.0 and b["freeze"] == 0.75 and b["duration"] == pytest.approx(1.75)
    assert (b["src_in"], b["src_out"]) == (0.0, 2.0)
    # Clamped to the allowed range; the length follows window / speed.
    b = items(await run({"overrides": {"b": {"speed": 100, "freeze": 60}}}))["b"]
    assert b["speed"] == 4.0 and b["freeze"] == 10.0 and b["duration"] == pytest.approx(10.5)
    # A held frame's in point moves by hand.
    src = program('p.shot("h", "a", src=(1.0, 1.0), hold=True, dur=1.0)')
    h = items(await run({"overrides": {"h": {"in_delta": 0.5}}}, src=src))["h"]
    assert h["src_in"] == h["src_out"] == 1.5 and h["edited"] == ["in_delta"] and h["duration"] == 1.0


async def test_frame_grid_snaps_lengths_and_keeps_speed():
    src = program('''
        p.shot("x", "a", src=(0.01, 1.03))
        p.shot("y", "a", src=(0, 1), dur=1.01)
        p.card("z", dur=0.33)
    ''')
    it = items(await run(src=src))
    # At speed 1 the out point moves to the grid; a retimed shot keeps its window and adjusts speed.
    assert it["x"]["speed"] == 1.0 and it["x"]["duration"] == pytest.approx(24 / 24)
    assert it["x"]["src_out"] == pytest.approx(0.01 + 1.0)
    assert it["y"]["duration"] == pytest.approx(1.0) and it["y"]["speed"] == pytest.approx(1.0)
    assert it["y"]["src_out"] == 1.0
    assert it["z"]["duration"] == pytest.approx(8 / 24)
    # A clip never runs past its take to reach the grid.
    src = program('p.shot("t", "a", src=(3.97, 5.0))')  # 24.7 frames
    t = items(await run(src=src))["t"]
    assert t["src_out"] <= 5.0 and t["duration"] == 1.0


async def test_transition_records_what_was_asked_when_shortened():
    src = program('''
        p.shot("a", "a", src=(0, 1))
        p.shot("b", "b", transition=("dissolve", 3.0))
    ''')
    tl = await run(src=src)
    assert items(tl)["b"]["transition"] == {"kind": "dissolve", "duration": 0.791667, "asked": 3.0}
    assert summarize_timeline(tl)["items"][1]["transition"] == "dissolve 0.79s (shortened from 3s to fit)"


# ---- text ------------------------------------------------------------------------------------

async def test_text_fades_with_its_shots_and_by_hand():
    it = items(await run())
    # Over b: in with the second half of b's dissolve, out with the dip into c (its first half).
    assert it["tb"]["start"] == it["b"]["start"] + 0.25
    assert (it["tb"]["fade_in"], it["tb"]["fade_out"]) == (0.25, 0.25)
    assert (it["tbc"]["fade_in"], it["tbc"]["fade_out"]) == (0.25, 0.0)
    was = items(await run(rules=1))
    assert was["tb"]["start"] == was["b"]["start"] and was["tb"]["fade_in"] == 0.5
    assert (it["cap"]["fade_in"], it["cap"]["fade_out"]) == (0.0, 0.0)
    assert it["tb"]["size"] == 1.0 and it["tb"]["font_size"] == round(0.052 * 720)
    assert it["tb"]["position"] is None
    edits = {"overrides": {"tb": {"fade": 0.4, "size": 2.0, "position": [0.25, 0.75]},
                           "cap": {"fade": 9, "size": 0.01}}}
    it = items(await run(edits))
    assert (it["tb"]["fade_in"], it["tb"]["fade_out"]) == (0.4, 0.4)
    assert it["tb"]["size"] == 2.0 and it["tb"]["font_size"] == 2 * round(0.052 * 720)
    assert it["tb"]["position"] == [0.25, 0.75]
    assert set(it["tb"]["edited"]) == {"fade", "size", "position"}
    # Clamped: at most 2 s, and never more than half the text's time on screen.
    assert (it["cap"]["fade_in"], it["cap"]["fade_out"]) == (0.5, 0.5)
    assert it["cap"]["size"] == 0.4
    # fade= in the program.
    src = program('''
        a = p.shot("a", "a", src=(0, 2))
        p.text("t", "Hi", over=a, fade=0.3)
    ''')
    assert items(await run(src=src))["t"]["fade_in"] == 0.3


async def test_sound_fades_by_hand():
    it = items(await run({"overrides": {"music": {"fade_in": 2.0, "fade_out": 0.5}}}))["music"]
    assert (it["fade_in"], it["fade_out"]) == (2.0, 0.5)
    assert it["base"]["fade_out"] == 1.0 and set(it["edited"]) == {"fade_in", "fade_out"}


# ---- removal and order -----------------------------------------------------------------------

async def test_removing_a_shot_takes_what_is_over_it_and_keeps_the_rest():
    tl = await run({"overrides": {"b": {"hidden": True, "speed": 2.0}, "a": {"volume_db": -6}}})
    it = items(tl)
    assert main_ids(tl) == ["a", "c"]
    assert tl["removed"] == [{"id": "b", "label": "B", "kind": "clip", "line": 5, "media_id": 3}]
    assert "tb" not in it  # text over b goes with it
    # Text over b and c stays on c, and fades with c's dip.
    assert (it["tbc"]["start"], it["tbc"]["duration"], it["tbc"]["fade_in"]) == (2.0, 2.0, 0.25)
    assert it["a"]["out"] == {"kind": "dip", "duration": 0.25, "color": "#000000"}
    # Text inside c moves with c; music that ran to the end of the shots still does.
    assert it["cap"]["start"] == 2.5
    assert it["music"]["duration"] == 4.0 and it["music"]["fade_out"] == 1.0
    assert tl["duration"] == 4.0
    assert tl["order"] == {"program": ["a", "b", "c"], "hand": False}
    # The removed shot's edits are stored, not stray.
    assert tl["orphans"] == [] and tl["warnings"] == []
    s = summarize_timeline(tl)
    assert s["removed"] == ["b"]
    assert any(line.startswith("Removed by hand: b.") for line in format_summary(s))


async def test_hand_order_moves_transitions_layers_and_text_with_their_shots():
    tl = await run({"order": ["c", "a"]})
    it = items(tl)
    # b is not mentioned, so it stays after a, the item it follows in the program.
    assert main_ids(tl) == ["c", "a", "b"]
    assert tl["order"] == {"program": ["a", "b", "c"], "hand": True}
    # The first item has no transition in (its own is kept for later); b keeps its dissolve.
    assert it["c"]["transition"] == {"kind": "cut", "duration": 0.0} and it["c"]["base"]["transition"]["kind"] == "dip"
    assert it["a"]["start"] == 2.0 and it["b"]["start"] == 3.5 and it["b"]["transition"]["kind"] == "dissolve"
    assert it["pip"]["start"] == 2.0 and it["pip"]["follows"] == "a"
    # Text over b and c, which are no longer next to each other, stays on b.
    assert (it["tbc"]["start"], it["tbc"]["duration"], it["tbc"]["fade_in"]) == (3.75, 1.75, 0.25)
    assert it["tb"]["start"] == 3.75
    assert it["cap"]["start"] == 0.5  # inside c, so it moves with c
    assert tl["warnings"] == ["'tbc' was shown over 'b', 'c', which the hand order no longer keeps together, "
                              "so it is shown over 'b' only"]
    assert it["music"]["start"] == 0.0 and it["music"]["duration"] == 5.5  # a bed stays put
    s = summarize_timeline(tl)
    assert s["hand_order"] == ["c", "a", "b"]
    assert any(line.startswith("Shot order set by hand: c, a, b.") for line in format_summary(s))
    # c back in the middle: its dip comes back.
    it = items(await run({"order": ["a", "c", "b"]}))
    assert it["c"]["transition"]["kind"] == "dip" and it["a"]["out"]["kind"] == "dip"
    # Unknown ids are ignored, and the program's own order is no hand order.
    tl = await run({"order": ["gone", "a", "b", "c"]})
    assert tl["order"]["hand"] is False and tl["warnings"] == []
    tl = await run({"order": "c,a"})
    assert main_ids(tl) == ["a", "b", "c"] and any("hand order" in w for w in tl["warnings"])


async def test_frozen_and_sped_up_shots_read_plainly_in_the_summary():
    s = summarize_timeline(await run({"overrides": {"b": {"speed": 2.0, "freeze": 1.0}}}))
    row = next(r for r in s["items"] if r["id"] == "b")
    assert row["speed"] == 2.0 and row["freeze"] == 1.0
    line = next(line for line in format_summary(s) if line.startswith("  b "))
    assert "plays at 2x speed" in line and "last frame held 1.00 s" in line


def test_merge_edits_carries_the_hand_order():
    saved = {"overrides": {}, "takes": {}, "params": {}, "order": ["b", "a"]}
    assert merge_edits(saved, None)["order"] == ["b", "a"]
    assert merge_edits(saved, {"order": ["a", "b"]})["order"] == ["a", "b"]
    assert "order" not in merge_edits(saved, {"order": None})
    assert "order" not in merge_edits({"overrides": {}}, {"params": {"x": 1}})
    assert "order" not in merge_edits(saved, {"order": "b,a"})
    # Round 1 shapes are unchanged.
    assert merge_edits({"overrides": {"a": {"mute": True}}}, {}) == {
        "overrides": {"a": {"mute": True}}, "takes": {}, "params": {}}


# ---- added by hand --------------------------------------------------------------------------

async def test_added_shot_takes_its_place_and_can_be_moved_and_edited():
    added = {"new": {"kind": "shot", "slot": "sq", "dur": 3, "after": "a"}}
    tl = await run({"added": added})
    assert main_ids(tl) == ["a", "new", "b", "c"]
    assert tl["order"] == {"program": ["a", "new", "b", "c"], "hand": False}
    it = items(tl)
    assert it["new"]["added"] is True and it["new"]["duration"] == 3.0
    plain = items(await run())
    assert it["tb"]["start"] - 0.25 == it["b"]["start"] == pytest.approx(plain["b"]["start"] + 3.5 - 0.5, abs=0.05)

    first = await run({"added": {"new": {**added["new"], "after": None}}})
    assert main_ids(first) == ["new", "a", "b", "c"]
    # What it stood behind is gone from the program: it goes last.
    assert main_ids(await run({"added": {"new": {**added["new"], "after": "zzz"}}}))[-1] == "new"
    moved = await run({"added": added, "order": ["b", "new", "a", "c"], "overrides": {"new": {"dur_delta": -1}}})
    assert main_ids(moved) == ["b", "new", "a", "c"] and moved["order"]["hand"] is True
    assert items(moved)["new"]["duration"] == 2.0
    assert "added by hand" in "\n".join(format_summary(summarize_timeline(tl)))


async def test_split_keeps_words_over_both_pieces_and_can_be_split_again():
    # "b" plays 0-2 of its take; cut at 0.8 and then the second piece at 1.5.
    edits = {
        "overrides": {"b": {"out_delta": -1.2, "trim_take": "b1"}, "b2": {"out_delta": -0.5, "trim_take": "b1"}},
        "added": {
            "b3": {"kind": "shot", "slot": "b", "src": [1.5, 2.0], "after": "b2", "piece_of": "b2"},
            "b2": {"kind": "shot", "slot": "b", "src": [0.8, 2.0], "after": "b", "piece_of": "b"},
        },
    }
    before, tl = await run(), await run(edits)
    assert main_ids(tl) == ["a", "b", "b2", "b3", "c"]
    it, was = items(tl), items(before)
    assert tl["duration"] == pytest.approx(before["duration"], abs=0.06)
    assert it["tb"]["start"] == was["tb"]["start"]
    assert it["tb"]["duration"] == pytest.approx(was["tb"]["duration"], abs=0.06)
    assert it["b"]["src_out"] == pytest.approx(it["b2"]["src_in"], abs=0.05)
    assert tl["orphans"] == [] and tl["warnings"] == before["warnings"]


async def test_added_words_and_sound_and_removing_any_of_them():
    edits = {"added": {
        "hi": {"kind": "text", "text": "Hi", "style": "title", "over": "b"},
        "bang": {"kind": "audio", "slot": "m", "at": 1.0, "src": [0, 2]},
    }}
    it = items(await run(edits))
    assert (it["hi"]["start"], it["hi"]["duration"]) == (it["b"]["start"] + 0.25, it["b"]["duration"] - 0.25)
    assert (it["bang"]["start"], it["bang"]["duration"]) == (1.0, 2.0)
    # A sound added at a time stays there whatever moves; the words go with their shot.
    moved = items(await run({**edits, "order": ["b", "a", "c"]}))
    assert moved["hi"]["start"] == 0.0 and moved["bang"]["start"] == 1.0
    shifted = items(await run({**edits, "overrides": {"bang": {"shift": 0.5}, "cap": {"shift": 0.25}}}))
    assert shifted["bang"]["start"] == 1.5
    assert shifted["cap"]["start"] == pytest.approx(it["cap"]["start"] + 0.25, abs=0.03)

    tl = await run({**edits, "overrides": {i: {"hidden": True} for i in ("hi", "music", "tb", "pip")}})
    assert not {"hi", "music", "tb", "pip"} & set(items(tl))
    assert {r["id"] for r in tl["removed"]} == {"hi", "music", "tb", "pip"}
    # Words over a shot that is gone go with it.
    gone = await run({"added": {"hi": {**edits["added"]["hi"], "over": "zzz"}}})
    assert "hi" not in items(gone)


async def test_music_under_everything_runs_on_under_added_shots():
    src = program('''
        p.shot("a", "a", src=(0, 2))
        p.audio("music", "m", at=0, src=(0, p.now), fade_out=1)
    ''')
    tl = await run({"added": {"new": {"kind": "shot", "slot": "b", "after": "a"}}}, src=src)
    assert tl["duration"] == 7.0
    music = items(tl)["music"]
    assert music["duration"] == 7.0 and music["fade_out"] == 1.0


async def test_an_added_item_that_cannot_be_shown_is_set_aside():
    tl = await run({"added": {"x": {"kind": "shot", "slot": "nope", "after": "a"}}})
    assert main_ids(tl) == ["a", "b", "c"] and any("'x' was added by hand" in w for w in tl["warnings"])
    # The program now has an item of that name: it is the program's.
    same = await run({"added": {"b": {"kind": "shot", "slot": "c", "after": "a"}}})
    assert main_ids(same) == ["a", "b", "c"] and same["warnings"] == (await run())["warnings"]


def test_added_items_merge_whole_and_none_takes_one_back():
    saved = {"added": {"x": {"kind": "text", "text": "a", "over": "b"}}, "clips": {"x": [1]}}
    merged = merge_edits(saved, {"added": {"x": None, "y": {"kind": "text", "text": "b", "over": "b"}}, "clips": {"x": None}})
    assert set(merged["added"]) == {"y"} and "clips" not in merged


async def test_unnamed_shots_are_called_by_their_place():
    src = program('''
        p.shot("shot-1", "a", src=(0, 1))
        p.card("card", dur=1)
        p.shot("shot-2", "b", src=(0, 1))
        p.shot("ending", "c", src=(0, 1))
    ''')
    edits = {"order": ["shot-2", "shot-1", "card", "ending"], "added": {"clip-1f0ab": {"kind": "shot", "slot": "b", "src": [0, 1], "after": "ending"}}}
    names = {i["id"]: i["label"] for i in items(await run(edits, src=src)).values()}
    assert names == {"shot-2": "Shot 1", "shot-1": "Shot 2", "card": "Card", "ending": "Ending", "clip-1f0ab": "Shot 4"}


async def test_a_voice_line_goes_with_the_shot_it_starts_in_and_music_stays():
    src = program('''
        for name in ("a", "b", "c"):
            s = p.shot(name, name, src=(0, 2))
            p.audio("vo-" + name, "m", at=s.start + 0.25, src=(0, 2.1))
        p.audio("music", "m", at=0, src=(0, p.now))
    ''')
    it = items(await run({"order": ["c", "a", "b"]}, src=src))
    for name in ("a", "b", "c"):
        assert it["vo-" + name]["start"] == pytest.approx(it[name]["start"] + 0.25, abs=0.05)
    assert it["music"]["start"] == 0.0 and it["music"]["duration"] == 6.0
    gone = items(await run({"overrides": {"b": {"hidden": True}}}, src=src))
    assert "vo-b" not in gone and gone["vo-c"]["start"] == pytest.approx(2.25, abs=0.05)


async def test_a_video_saved_under_older_rules_keeps_them():
    edits = {"overrides": {"a": {"out_delta": -1.0, "trim_take": "a1"}}, "takes": {"a": "a2"}}
    old, new = await run(edits, rules=1), await run(edits)
    assert (old["rules"], items(old)["a"]["duration"]) == (1, 2.0) and any("set aside" in w for w in old["warnings"])
    assert (new["rules"], items(new)["a"]["duration"]) == (RULES, 1.0)


async def test_words_never_show_through_each_other_at_a_dissolve():
    src = program('''
        a = p.shot("a", "a", src=(0, 2))
        b = p.shot("b", "b", src=(0, 2), transition=("dissolve", 1))
        p.text("one", "One", over=a)
        p.text("two", "Two", over=b)
    ''')
    it = items(await run(src=src))
    assert it["one"]["start"] + it["one"]["duration"] == it["two"]["start"] == 1.5
    assert it["one"]["fade_out"] == it["two"]["fade_in"] == 0.5


async def test_words_are_given_their_time_by_hand():
    it = items(await run({"overrides": {"tb": {"in_delta": 0.5, "out_delta": -0.25}, "cap": {"in_delta": 0.25, "out_delta": 0.25}}}))
    was = items(await run())
    assert it["tb"]["start"] == was["tb"]["start"] + 0.5 and it["tb"]["duration"] == was["tb"]["duration"] - 0.75
    assert (it["cap"]["start"], it["cap"]["duration"]) == (was["cap"]["start"] + 0.25, was["cap"]["duration"])
    assert {"in_delta", "out_delta"} == set(it["tb"]["edited"]) and it["tb"]["fade_in"] == 0.0
    # Within the video, and never gone.
    tl = await run({"overrides": {"tb": {"in_delta": -99, "out_delta": 99}, "cap": {"out_delta": -99}}})
    it = items(tl)
    assert (it["tb"]["start"], it["tb"]["duration"]) == (0.0, tl["duration"]) and it["cap"]["duration"] >= 0.2


async def test_the_video_fades_out_at_its_end():
    tl = await run({"params": {"@end_fade": 1.0}})
    it = items(tl)
    assert tl["end_fade"] == 1.0 and it["c"]["out"] == {"kind": "dip", "duration": 1.0, "color": "#000000"}
    assert it["tbc"]["fade_out"] == 1.0 and it["music"]["fade_out"] == 1.0 and tl["warnings"] == []
    src = program('''
        p.shot("a", "a", src=(0, 2))
        p.audio("m", "m", at=0)
        p.fade_out(0.5)
    ''')
    it = items(await run(src=src))
    assert it["a"]["out"]["duration"] == 0.5 and (it["m"]["duration"], it["m"]["fade_out"]) == (2.0, 0.5)
    assert items(await run({"params": {"@end_fade": 0}}, src=src))["a"]["out"] is None


async def test_what_was_added_stays_put_whatever_the_order_it_is_stored_in():
    added = {
        "zz": {"kind": "shot", "slot": "b", "src": [1.0, 2.0], "after": "b", "piece_of": "b"},
        "aa": {"kind": "text", "text": "x", "over": "b"},
    }
    edits = {"added": added, "overrides": {"b": {"out_delta": -1.0, "trim_take": "b1"}}}
    it = items(await run(edits))
    assert it["aa"]["duration"] < it["tb"]["duration"]


# ---- shape and looks ------------------------------------------------------------------------

async def test_another_shape_by_hand_fits_what_the_program_placed():
    tl = await run({"params": {"@shape": [720, 1280]}})
    assert (tl["width"], tl["height"], tl["shape"]) == (720, 1280, [1280, 720])
    it = items(tl)
    assert it["a"]["area"] == {"x": 0.0, "y": 0.0, "w": 720.0, "h": 1280.0}
    # A picture in the top left quarter-width corner stays there.
    assert it["pip"]["area"] == {"x": 0.0, "y": 0.0, "w": 180.0, "h": 320.0}
    # Words keep their size against the short side, which did not change.
    plain = items(await run())
    assert it["tb"]["font_size"] == plain["tb"]["font_size"]
    assert not tl["warnings"]
    said = "\n".join(format_summary(summarize_timeline(tl)))
    assert "720x1280" in said and "shape by hand" in said and "1280x720" in said
    bad = await run({"params": {"@shape": [1, "x"]}})
    assert (bad["width"], bad["height"]) == (1280, 720)


async def test_look_color_and_font_by_hand():
    tl = await run({"overrides": {"tb": {"look": "box", "color": "#ffe14d", "font": "Bangers-Regular"},
                                  "cap": {"look": "glitter", "font": "Nope"}}})
    it = items(tl)
    # Old names still mean what they meant: "box" is the pill, a font file is its family.
    assert (it["tb"]["look"], it["tb"]["color"].upper(), it["tb"]["font"]) == ("pill", "#FFE14D", "Bangers")
    assert it["tb"]["look_style"]["box"] and it["tb"]["draw"] == "doodla"
    assert it["cap"]["look"] == "plain" and len(tl["warnings"]) == 2
    # A video saved under older rules maps the same edits onto doodla's looks and fonts too.
    old = items(await run({"overrides": {"tb": {"look": "box", "color": "#ffe14d", "font": "Bangers-Regular"}}}, rules=5))
    assert (old["tb"]["look"], old["tb"]["font"], old["tb"]["draw"]) == ("pill", "Bangers", "doodla")
    src = program('a = p.shot("a", "a")\np.text("t", "Hi", over=a, look="outline")')
    assert items(await run(src=src))["t"]["look"] == "outline"


async def test_a_trimmed_shot_keeps_its_length_on_a_take_of_another_length():
    """Trimmed to 3 of 5 seconds, then swapped for a take of 4: it stays 3 seconds."""
    slots = {"x": {"kind": "clip", "takes": [take("t1", 1, duration=5.0), take("t2", 2, duration=4.0)]}}
    src = program('p.shot("x", "x")')
    edits = {"overrides": {"x": {"out_delta": -2.0, "trim_take": "t1"}}, "takes": {"x": "t2"}}
    new = await run_program(program_source=src, slots=slots, edits=edits)
    old = await run_program(program_source=src, slots=slots, edits=edits, rules=2)
    assert items(new)["x"]["duration"] == 3.0 and items(old)["x"]["duration"] == 2.0


# ---- lengths, levels and music without arithmetic ---------------------------------------------

VOICED = {
    "x": {"kind": "clip", "takes": [{**take("t1", 1, duration=4.0), "sound": {"lufs": -30.0, "from": 0.0, "to": 4.0}}]},
    "say": {"kind": "audio", "takes": [{**take("v1", 2, duration=5.0, width=None, height=None, fps=None),
                                        "sound": {"lufs": -22.0, "from": 0.2, "to": 4.4}}]},
    "m": {"kind": "audio", "takes": [{**take("m1", 3, duration=6.0, width=None, height=None, fps=None),
                                      "sound": {"lufs": -12.0, "from": 0.0, "to": 6.0}}]},
}


async def voiced(body, edits=None):
    return await run_program(program_source=program(body), slots=VOICED, edits=edits)


async def test_a_shot_lasts_as_long_as_its_voice():
    it = items(await voiced("""
        a = p.shot("a", "x", last=p.take("say"), level=-34)
        p.audio("v", "say", at=a.start, level=-16)
        p.shot("b", "x", last=2.5)
        p.shot("c", "x", last=8)
    """))
    # Heard to 4.4 s and a little air: 5 s, reached by playing 4 s at 0.8 speed.
    assert (it["a"]["duration"], round(it["a"]["speed"], 2), it["a"]["freeze"], it["a"]["volume_db"]) == (5.0, 0.8, 0.0, -4.0)
    assert it["v"]["gain_db"] == 6.0
    assert (it["b"]["duration"], it["b"]["src_out"], it["b"]["speed"]) == (2.5, 2.5, 1.0)
    assert (it["c"]["duration"], it["c"]["freeze"]) == (8.0, 3.0)  # slower, then its last frame
    card = items(await voiced('p.card("t", last=p.take("say"))'))
    assert card["t"]["duration"] == 5.0
    # Trimmed by hand, the hold goes like any other.
    held = items(await voiced('p.shot("c", "x", last=8)', {"overrides": {"c": {"freeze": 0, "trim_take": "t1"}}}))
    assert (held["c"]["duration"], held["c"]["freeze"]) == (5.0, 0.0)


async def test_music_runs_to_the_end_and_goes_down_under_a_voice():
    body = """
        a = p.shot("a", "x")
        b = p.shot("b", "x")
        p.shot("c", "x")
        p.audio("v", "say", at=b.start, level=-16)
        p.music("music", "m", label="Bossa")
    """
    tl = await voiced(body)
    sound = [i for i in items(tl).values() if i["slot"] == "m"]
    assert [(i["id"], round(i["start"], 1), i["label"]) for i in sound] == [
        ("music", 0.0, "Bossa"), ("music~2", 5.2, "Bossa")]
    # All but a second of the video: it ends there rather than starting over for a moment.
    nearly = await voiced('p.shot("a", "x")\np.shot("b", "x", last=3)\np.music("music", "m")')
    assert [i["id"] for i in items(nearly).values() if i["slot"] == "m"] == ["music"]
    assert tl["duration"] == 12.0 and tl["duration"] - sound[-1]["start"] - sound[-1]["duration"] < 1.5
    assert sound[0]["gain_db"] == -8.0 and sound[0]["fade_out"] == 0.8 and sound[1]["fade_out"] == 1.5
    assert {(e["t"], e["db"]) for e in sound[0]["envelope"]} == {(3.7, 0.0), (4.0, -10.0), (9.0, -10.0), (9.5, 0.0)}
    # A shot taken out by hand: the music still ends with the video, and can be turned or taken out itself.
    short = await voiced(body, {"overrides": {"c": {"hidden": True}, "music": {"gain_db": -3}}})
    last = [i for i in items(short).values() if i["slot"] == "m"][-1]
    assert short["duration"] == 8.0 and round(last["start"] + last["duration"], 2) == 8.0
    assert items(short)["music"]["gain_db"] == -3
    gone = await voiced(body, {"overrides": {"music": {"hidden": True}}})
    assert not [i for i in items(gone).values() if i.get("slot") == "m"]
    assert [r["id"] for r in gone["removed"]] == ["music"] and not gone["orphans"]


async def test_what_is_written_at_a_fixed_time_stays_with_its_shot():
    body = """
        p.shot("a", "a", src=(0, 4))
        p.shot("b", "b", src=(0, 4))
        c = p.shot("c", "c", src=(0, 4))
        print("once")
        p.text("fixed", "Over b", at=4.5, dur=1)
        p.audio("line", "m", at=8.5, src=(0, 2))
        p.audio("tied", "m", at=c.start + 1, src=(0, 1))
        p.audio("bed", "m", at=0, src=(0, 12))
    """
    trim = {"overrides": {"a": {"out_delta": -2.0, "trim_take": "a1"}}}
    tl = await run(trim, program(body))
    it = items(tl)
    assert (it["b"]["start"], it["fixed"]["start"], it["line"]["start"], it["tied"]["start"]) == (2.0, 2.5, 6.5, 7.0)
    assert (it["bed"]["start"], tl["duration"], tl["log"]) == (0.0, 10.0, ["once"])
    old = items(await run(trim, program(body), rules=2))
    assert (old["fixed"]["start"], old["line"]["start"]) == (4.5, 8.5)
    # A shot cut shorter than where its line started keeps the start of it.
    short = items(await run({"overrides": {"b": {"out_delta": -3.8, "trim_take": "b1"}}}, program(body)))
    assert short["fixed"]["start"] < short["b"]["start"] + short["b"]["duration"]


async def test_music_goes_down_under_speech_by_hand():
    body = """
        a = p.shot("a", "x", volume_db=12)
        b = p.shot("b", "x", mute=True)
        c = p.shot("c", "x", mute=True)
        p.audio("v", "say", at=c.start, src=(0, 2))
        p.audio("bed", "m", at=0)
    """
    it = items(await voiced(body, {"overrides": {"bed": {"duck": -12}}}))
    # Under the shot that is loud itself (-30 + 12 LUFS); the voice line comes after the music ended.
    assert [(e["t"], e["db"]) for e in it["bed"]["envelope"]][:3] == [(0.0, -12.0), (4.0, -12.0), (4.5, 0.0)]
    assert "duck" in it["bed"]["edited"]
    assert items(await voiced(body))["bed"]["envelope"] == []


async def test_a_picture_cut_to_another_shape_keeps_its_faces():
    slots = {"x": {"kind": "clip", "takes": [{**take("t1", 1, duration=4.0, width=1280, height=720), "focus": [0.8, 0.3]}]}}
    src = program('p.shot("x", "x")')
    tall = {"params": {"@shape": [720, 1280]}}
    it = items(await run_program(program_source=src, slots=slots, edits=tall))["x"]
    # The face, at 0.8 of the picture, ends up in the middle of what shows, as near as the picture reaches.
    assert it["crop"]["x"] < 0.8 < it["crop"]["x"] + it["crop"]["w"]
    assert abs((0.8 - it["crop"]["x"]) / it["crop"]["w"] - 0.5) < 0.2
    # As made, nothing is cut away and nothing moves; placed by hand it stays there.
    assert items(await run_program(program_source=src, slots=slots, edits=None))["x"]["frame"]["x"] == 0.0
    hand = {**tall, "overrides": {"x": {"frame": {"x": -1.0}}}}
    assert items(await run_program(program_source=src, slots=slots, edits=hand))["x"]["crop"]["x"] == 0.0
    assert items(await run_program(program_source=src, slots=slots, edits=tall, rules=2))["x"]["frame"]["x"] == 0.0


async def test_music_in_stretches_stays_put_when_shots_are_reordered():
    body = """
        a = p.shot("a", "a", src=(0, 4))
        b = p.shot("b", "b", src=(0, 4))
        c = p.shot("c", "c", src=(0, 4))
        p.audio("line", "m", at=b.start + 0.5, src=(0, 2))
        p.audio("one", "m", at=0, src=(0, 7))
        p.audio("two", "m", at=6.5, src=(0, 5.5))
    """
    it = items(await run({"order": ["a", "c", "b"]}, program(body)))
    assert (it["line"]["start"], it["one"]["start"], it["two"]["start"]) == (8.5, 0.0, 6.5)


async def test_dark_words_have_a_light_glow():
    from productions import looks

    src = program('a = p.shot("a", "a")\np.text("d", "Hi", over=a, color="#222222")\np.text("w", "Hi", over=a)')
    it = items(await run(src=src, rules=5))
    assert looks.resolved(it["d"]["look_style"])["shadow"]["color"] == "#FFFFFF"
    assert looks.resolved(it["w"]["look_style"])["shadow"]["color"] == "#000000"


async def test_the_pieces_of_a_split_sound_stay_together():
    """A line over 10-14 s cut at 12 s: `anchor` is where its recording began, `was_out` where it ended."""
    body = """
        p.shot("a", "a", src=(0, 4))
        p.shot("b", "b", src=(0, 4))
        c = p.shot("c", "c", src=(0, 5))
        p.audio("line", "m", at=c.start + 0.5, src=(1, 5))
        p.audio("fixed", "m", at=8.5, src=(1, 5))
    """
    piece = {"kind": "audio", "slot": "m", "at": 10.5, "src": [3, 5], "take": "m1", "was_out": 5.0, "anchor": 7.5}
    cut = {"out_delta": -2.0, "trim_take": "m1"}
    edits = {"overrides": {"line": cut, "fixed": cut},
             "added": {"line-2": {**piece, "piece_of": "line"}, "fixed-2": {**piece, "piece_of": "fixed"},
                       "line-3": {**piece, "piece_of": "line-2", "at": 11.5, "src": [4, 5]}}}
    edits["overrides"]["line-2"] = {"out_delta": -1.0, "trim_take": "m1"}

    def spans(tl):
        return {k: (v["start"], v["start"] + v["duration"]) for k, v in items(tl).items() if v["kind"] == "audio"}

    assert spans(await run(edits, program(body))) == {
        "line": (8.5, 10.5), "line-2": (10.5, 11.5), "line-3": (11.5, 12.5), "fixed": (8.5, 10.5), "fixed-2": (10.5, 12.5)}
    shorter = {**edits, "overrides": {**edits["overrides"], "a": {"out_delta": -2.0, "trim_take": "a1"}}}
    assert spans(await run(shorter, program(body))) == {
        "line": (6.5, 8.5), "line-2": (8.5, 9.5), "line-3": (9.5, 10.5), "fixed": (6.5, 8.5), "fixed-2": (8.5, 10.5)}
    # Moving the first by hand moves only that one.
    moved = {**edits, "overrides": {**edits["overrides"], "line": {**cut, "shift": -0.5}}}
    assert (spans(await run(moved, program(body)))["line"][0], spans(await run(moved, program(body)))["line-2"][0]) == (8.0, 10.5)


async def test_split_music_keeps_its_cut_and_can_be_kept_from_going_down():
    body = """
        a = p.shot("a", "x")
        b = p.shot("b", "x")
        p.audio("v", "say", at=b.start + 1, level=-16)
        p.music("music", "m", label="Bossa")
    """
    whole = items(await voiced(body))["music"]
    out = whole["src_out"]
    edits = {"overrides": {"music": {"out_delta": 2.0 - out, "trim_take": "t1"}},
             "added": {"music-2": {"kind": "audio", "slot": "m", "at": 2.0, "src": [2.0, out], "piece_of": "music",
                                   "take": whole["take"], "was_out": out, "anchor": 0.0}}}
    edits["overrides"]["music"]["trim_take"] = whole["take"]
    for more in ({}, {"b": {"out_delta": -3.0, "trim_take": items(await voiced(body))["b"]["take"]}}):
        tl = items(await voiced(body, {**edits, "overrides": {**edits["overrides"], **more}}))
        assert round(tl["music"]["start"] + tl["music"]["duration"], 2) == tl["music-2"]["start"] == 2.0
    assert whole["envelope"]
    off = items(await voiced(body, {"overrides": {"music": {"duck": 0}}}))["music"]
    assert off["envelope"] == [] and "duck" in off["edited"]


async def test_a_line_added_by_hand_goes_where_its_shot_goes():
    body = """
        p.shot("a", "a", src=(0, 4))
        p.shot("b", "b", src=(0, 4))
        p.shot("c", "c", src=(0, 4))
    """
    edits = {"added": {"line": {"kind": "audio", "slot": "m", "at": 5.0, "src": [0, 2]},
                       "bed": {"kind": "audio", "slot": "m", "at": 1.0, "src": [0, 10], "label": "Bed"}},
             "overrides": {"line": {"on": {"shot": "b", "offset": 1.0}}}}

    async def starts(**more):
        tl = items(await run({**edits, **more}, program(body)))
        return tl["line"]["start"], tl["bed"]["start"]

    def over(**ov):
        return {"overrides": {"line": {"on": {"shot": "b", "offset": 1.0}}, **ov}}

    assert await starts() == (5.0, 1.0)
    assert await starts(**over(a={"out_delta": -2.0, "trim_take": "a1"})) == (3.0, 1.0)
    assert await starts(order=["b", "a", "c"]) == (1.0, 1.0)
    assert await starts(overrides={"line": {"on": {"shot": "b", "offset": 1.0}, "shift": 0.5}}, order=["b", "a", "c"]) == (1.5, 1.0)
    # Its shot taken out, the line is still heard, where that shot was.
    assert await starts(**over(b={"hidden": True})) == (5.0, 1.0)
    assert items(await run(edits, program(body)))["line"]["label"] == "Music"


async def test_shots_end_on_the_beats_of_the_music():
    slots = {**SLOTS, "m": {"kind": "audio", "takes": [{**SLOTS["m"]["takes"][0], "rhythm": {"bpm": 120.0, "beats": [0.5 * n + 0.21 for n in range(40)]}}]}}
    body = """
        beats = p.beats("m", at=0)
        p.shot("a", "a", until=beats[4])
        p.shot("b", "b", until=beats[8], transition=("dissolve", 0.25))
        p.card("end", until=beats[10])
        p.music("music", "m")
    """
    tl = items(await run({}, program(body), slots=slots))
    ends = [round(tl[i]["start"] + tl[i]["duration"], 3) for i in ("a", "b", "end")]
    assert ends == [pytest.approx(t, abs=0.022) for t in (2.21, 4.21, 5.21)]
    # A shot trimmed by hand: the ones after it still end on theirs.
    tl = items(await run({"overrides": {"a": {"out_delta": -0.7, "trim_take": "a1"}}}, program(body), slots=slots))
    assert tl["b"]["start"] + tl["b"]["duration"] == pytest.approx(4.21, abs=0.022)
    # Music without a beat put in instead leaves a video, with a word about it.
    plain = await run({}, program(body))
    assert items(plain)["a"]["duration"] == 2.0 and any("no steady beat" in w for w in plain["warnings"])


def music_slots(bpm=108, duration=32, first=0.43, heard=0.23):
    rhythm = {"bpm": bpm, "beats": [first + i * 60 / bpm for i in range(200) if first + i * 60 / bpm < duration]}
    recording = {**take("m1", 6, duration=duration, width=None, height=None, fps=None),
                 "sound": {"lufs": -17, "from": heard, "to": duration}, "rhythm": rhythm}
    return {**SLOTS, "m": {"kind": "audio", "takes": [recording]}}


async def test_phrase_joins_stay_on_the_same_grid_through_a_long_cut():
    src = program("""
        beats = p.beats("m", at=1, loop_beats=16)
        for n in range(1, 18):
            p.card(str(n), until=beats[16*n])
        p.card("tail", until=155)
        p.music("bed", "m", at=1, loop_beats=16, label="Night")
    """)
    timeline = await run({}, src, slots=music_slots())
    parts = items(timeline)
    loop, = summarize_timeline(timeline)["music_loops"]
    assert loop == {"id": "bed", "beats": 16, "period": 8.888889, "passes": 18, "crossfade": 0.8}
    assert not timeline["warnings"]
    assert parts["bed"]["start"] == 1 and parts["bed"]["src_in"] == 0.23
    previous = parts["bed"]
    for n in range(1, 18):
        audio = parts[f"bed~{n + 1}"]
        assert audio["media_id"] == 6 and audio["label"] == "Night"
        assert audio["fade_in"] == previous["fade_out"] == 0.8
        assert previous["start"] + previous["duration"] - audio["start"] == pytest.approx(0.8, abs=2/24)
        # Even at nonintegral frames the source offset compensates for frame rounding.
        onset = audio["start"] - audio["src_in"] + 0.43
        assert onset == pytest.approx(1.2 + n * 16 * 60/108, abs=2e-6)
        cut = parts[str(n)]
        assert cut["start"] + cut["duration"] == pytest.approx(onset, abs=0.5/24)
        previous = audio
    assert previous["start"] + previous["duration"] == pytest.approx(155, abs=1e-5)
    assert previous["fade_out"] == 1.5


async def test_music_intro_plays_once_and_the_whole_phrase_repeats_on_the_grid():
    src = program("""
        beats = p.beats("m", at=1, loop_beats=16)
        p.card("lead", until=beats[16])
        p.card("repeat", until=beats[32])
        p.card("tail", until=23)
        p.music("bed", "m", at=1, loop_beats=16)
    """)
    parts = items(await run({}, src, slots=music_slots(bpm=120, first=3.25, heard=0.25)))
    assert parts["bed"]["src_in"] == 0.25
    assert parts["bed"]["src_out"] >= 11.25
    for n, card in enumerate(("repeat", "tail"), 1):
        audio = parts[f"bed~{n + 1}"]
        assert audio["src_in"] == 3.25
        assert audio["start"] == parts[card]["start"] == 4 + 8 * n
    assert parts["bed~2"]["src_out"] >= 11.25
    assert parts["bed~3"]["duration"] == 3


async def test_automatic_alignment_and_old_edits():
    slots = music_slots(bpm=120, duration=10.85, heard=0, first=0.1)
    src = program('p.card("a", dur=24)\np.music("bed", "m")')
    now = await run({}, src, slots=slots)
    assert now["music_loops"][0]["beats"] == 20
    third = items(now)["bed~3"]
    assert third["start"] - third["src_in"] == pytest.approx(20, abs=1e-5)
    old = await run({}, src, slots=slots, rules=6)
    assert "music_loops" not in old
    assert items(old)["bed~2"]["start"] - items(old)["bed~2"]["src_in"] == pytest.approx(10.05, abs=1e-5)
    explicit = await run({"overrides": {"bed~2": {"gain_db": -7}}}, src.replace('"m")', '"m", loop_beats=16)'),
                         slots=slots, rules=6)
    second = items(explicit)["bed~2"]
    assert second["start"] - second["src_in"] == pytest.approx(8, abs=1e-5) and second["gain_db"] == -7
    once = await run({}, src.replace("dur=24", "dur=10.8"), slots=slots)
    assert "music_loops" not in once and "bed~2" not in items(once)


def test_slightly_early_first_beat_cannot_shift_every_repeat():
    from productions.program import Take, music_cycle

    recording = music_slots(bpm=120, first=0.19, heard=0.20)["m"]["takes"][0]
    cycle = music_cycle(Take("m", "audio", recording), 16)
    grid = cycle.beat_times(0)
    assert grid[0] == 0 and grid[16 * 17] == 136 and grid[16 * 17 + 1] == 136.49
    assert cycle.period == pytest.approx(8, abs=1e-9)


async def test_missing_or_unusable_grid_and_invalid_loop_lengths():
    src = program('p.card("a", dur=18)\np.music("bed", "m", loop_beats=16)')
    for slots in (VOICED, music_slots(duration=6)):
        timeline = await run({}, src, slots=slots)
        assert "music_loops" not in timeline and "bed~2" in items(timeline)
        assert any("timed crossfades" in w for w in timeline["warnings"])
    for bad in ("True", "0", "-2", "8.5", '"16"'):
        with pytest.raises(ProductionProgramError, match="loop_beats"):
            await run({}, src.replace("beats=16", f"beats={bad}"), slots=music_slots())
    mismatch = await run({}, src.replace('p.card(', 'p.beats("m", loop_beats=8)\n    p.card('), slots=music_slots())
    assert any("same loop_beats" in w for w in mismatch["warnings"])


async def test_a_cut_at_a_set_time_stays_when_a_shot_changes_speed_or_length():
    body = """
        p.shot("a", "a", src=(0, 2), until=2)
        p.shot("b", "a", until=4)
        p.shot("c", "a", until=6)
        p.shot("d", "a", src=(0, 1))
    """

    async def lengths(rules=None, **overrides):
        for ov in overrides.values():
            if "out_delta" in ov:
                ov["trim_take"] = "a1"
        tl = await run({"overrides": overrides}, program(body), **({"rules": rules} if rules else {}))
        return [round(items(tl)[i]["duration"], 2) for i in "abcd"], items(tl)

    # Slower, faster, and so fast that the clip runs out and holds its last frame: every cut stays.
    for speed in (0.5, 2.0, 4.0):
        now, it = await lengths(a={"speed": speed})
        assert now == [2.0, 2.0, 2.0, 1.0] and it["a"]["speed"] == speed
    assert round(it["a"]["src_out"], 2) == 5.0 and it["a"]["freeze"] == 0.75
    # To the frame, wherever the time falls between two.
    for until in (2.2, 2.21, 2.23):
        tl = await run({"overrides": {"a": {"speed": 2.0}}}, program(f'p.shot("a", "a", until={until})\np.shot("b", "a", src=(0, 1))'))
        assert items(tl)["b"]["start"] == pytest.approx(round(until * 24) / 24, abs=1e-3)
    # With a single frame of the clip left, too.
    tl = await run({"overrides": {"a": {"speed": 4.0}}}, program('p.shot("a", "a", src=(4.95, 5), until=2)\np.shot("b", "a", src=(0, 1))'))
    assert items(tl)["b"]["start"] == 2.0
    # With no set time its length follows, as ever.
    assert (await lengths(d={"speed": 0.5}))[0] == [2.0, 2.0, 2.0, 2.0]
    # A longer shot takes from the next, down to half a second; then the one after that gives.
    assert (await lengths(a={"out_delta": 1.0}))[0] == [3.0, 1.0, 2.0, 1.0]
    assert (await lengths(a={"out_delta": 2.5}))[0] == [4.5, 0.5, 1.0, 1.0]
    # The same for one that was slowed or trimmed itself.
    assert (await lengths(a={"out_delta": 1.0}, b={"speed": 0.5}))[0] == [3.0, 1.0, 2.0, 1.0]
    assert (await lengths(a={"out_delta": 1.4}, b={"out_delta": -1.0}))[0][1] == 0.5
    # One trimmed by hand is as long at another speed, with its trim written for that speed.
    assert (await lengths(a={"out_delta": -2.0, "speed": 2.0}))[0][0] == 1.0
    # A trim made on purpose is kept, however short.
    assert (await lengths(b={"out_delta": -1.7}))[0][1] == 0.29
    # A video saved under the rules before keeps its layout.
    assert (await lengths(3, a={"speed": 0.5}))[0][0] == 4.0


async def test_split_sounds_survive_what_is_done_to_their_other_half():
    body = """
        p.shot("a", "a", src=(0, 4))
        c = p.shot("b", "b", src=(0, 4))
        p.audio("line", "m", at=c.start + 1, src=(0, 4))
    """
    piece = {"kind": "audio", "slot": "m", "at": 7.0, "src": [2, 4], "take": "m1", "was_out": 4.0, "anchor": 5.0, "piece_of": "line"}
    edits = {"added": {"line-2": piece}, "overrides": {
        "line": {"out_delta": -2.0, "trim_take": "m1", "hidden": True}, "a": {"out_delta": -2.0, "trim_take": "a1"}}}
    assert items(await run(edits, program(body)))["line-2"]["start"] == 5.0
    # Given a recording of its own, the other half keeps the old one.
    slots = {**SLOTS, "own": {"kind": "audio", "takes": [take("m1", 6, duration=60.0), take("t2", 9, duration=1.5)]}}
    edits = {"added": {"line-2": piece}, "takes": {"own": "t2"}, "overrides": {
        "line": {"out_delta": -2.0, "trim_take": "m1"}, "line-2": {"slot": "own", "in_delta": -2, "shift": 2, "trim_take": "t2"}}}
    tl = items(await run(edits, program(body), slots=slots))
    assert (tl["line"]["media_id"], tl["line-2"]["media_id"], tl["line-2"]["start"]) == (6, 9, 7.0)


async def test_a_shots_own_sound_by_itself_stays_in_step_with_the_picture():
    body = 'p.shot("a", "a", src=(0, 4))\np.shot("b", "b", src=(0, 4))'
    edits = {"added": {"own": {"kind": "audio", "slot": "b", "at": 4.0, "src": [0, 4], "label": "B (sound)"}},
             "overrides": {"own": {"on": {"shot": "b", "offset": 0, "src": 0.0, "take": "b1"}},
                           "b": {"mute": True, "in_delta": 1.0, "trim_take": "b1"}}}
    own = items(await run(edits, program(body)))["own"]
    # The first second went with the picture's.
    assert (own["start"], own["src_in"], own["duration"]) == (4.0, 1.0, 3.0)


async def test_music_goes_down_under_voices_and_not_under_effects():
    body = 'p.shot("a", "a")\np.shot("b", "b")\np.audio("boom", "fx", at=1)\np.music("music", "m")'
    fx = take("f1", 8, duration=2.0, width=None, height=None, fps=None)
    for effect, dips in ((True, False), (False, True)):
        slots = {**SLOTS, "fx": {"kind": "audio", "takes": [{**fx, **({"effect": True} if effect else {})}]}}
        tl = items(await run({}, program(body), slots=slots))
        assert any(p["db"] < 0 for p in tl["music"]["envelope"]) is dips


async def test_music_changes_where_a_shot_begins():
    body = """
        p.shot("a", "a", src=(0, 4))
        b = p.shot("b", "b", src=(0, 4))
        p.shot("c", "c", src=(0, 4))
        p.music("one", "m", until=b)
        p.music("two", "m2", at=b)
    """
    slots = {**SLOTS, "m2": {"kind": "audio", "takes": [take("n1", 7, duration=60.0, width=None, height=None, fps=None)]}}

    async def spans(edits):
        tl = items(await run(edits, program(body), slots=slots))
        assert not any(p["db"] < 0 for i in ("one", "two") for p in tl[i]["envelope"])  # music is no voice
        return [(tl[i]["start"], round(tl[i]["start"] + tl[i]["duration"], 1)) for i in ("one", "two")]

    assert await spans({}) == [(0.0, 4.8), (4.0, 12.0)]
    # With the shots before it trimmed, the change goes along.
    assert await spans({"overrides": {"a": {"out_delta": -2.0, "trim_take": "a1"}}}) == [(0.0, 2.8), (2.0, 10.0)]


async def test_a_picture_on_top_is_added_placed_and_timed_by_hand():
    logo = {"kind": "still", "takes": [take("l1", 9, width=200, height=100, duration=None)]}
    slots = {**SLOTS, "logo": logo}
    body = 'p.shot("a", "a", src=(0, 2))\np.shot("b", "b", src=(0, 2), transition=("dissolve", 0.5))\np.shot("c", "a", src=(0, 1))'
    w, h = 1280, 720

    async def top(added, order=None, more=None, **ov):
        edits = {"added": {"top": {"kind": "layer", "slot": "logo", **added}, **(more or {})}, "overrides": {"top": ov}}
        tl = await run({**edits, **({"order": order} if order else {})}, program(body), slots=slots)
        assert not tl["warnings"]
        return items(tl).get("top")

    it = await top({"over": "b"}, place={"x": 0.8, "y": 0.2, "w": 0.25}, opacity=0.5)
    # In its own shape, a quarter of the frame wide, for as long as its shot and in with its transition.
    assert it["area"] == {"x": 0.8 * w - 160, "y": 0.2 * h - 80, "w": 320.0, "h": 160.0} and it["opacity"] == 0.5
    assert (it["start"], it["duration"], it["follows"]) == (1.5, 2.0, "b")
    # The whole frame, and later than its shot: then it cuts in.
    it = await top({"over": "b"}, place={"full": True}, from_delta=0.5, to_delta=-0.5)
    assert (it["box"]["w"], it["box"]["h"], it["start"], it["duration"], it["follows"]) == (w, h, 2.0, 1.0, None)
    # Over the whole video, whatever the order and what is added to it.
    assert (await top({"through": True}))["duration"] == 4.5
    assert (await top({"through": True}, order=["c", "a", "b"]))["duration"] == 4.5
    extra = {"x": {"kind": "shot", "slot": "a", "src": [0, 1], "after": "c"}}
    assert (await top({"through": True}, more=extra))["duration"] == 5.5
    assert (await top({"through": True}))["through"] is True
    # One the program zoomed into keeps what is seen of it.
    zoomed = program('a = p.shot("a", "a", src=(0, 2))\np.layer("pip", "b", over=a, box={"x": 0, "y": 0, "w": 320, "h": 320})')
    ov = {"frame": {"mode": "fit", "zoom": 2.0}}
    seen = items(await run({"overrides": {"pip": ov}}, zoomed))["pip"]
    moved = items(await run({"overrides": {"pip": {**ov, "place": {"x": 0.5, "y": 0.5, "w": 0.25}}}}, zoomed))["pip"]
    assert moved["crop"] == seen["crop"] and moved["box"]["w"] == 320 and moved["box"]["h"] == pytest.approx(320 * seen["box"]["h"] / seen["box"]["w"], abs=0.1)
    # Nor are two that wait for each other.
    ring = {"added": {i: {"kind": "layer", "slot": "logo", "over": o} for i, o in (("x", "y"), ("y", "x"))}}
    assert "x" not in items(await run(ring, program(body), slots=slots))
    # A field that is not a shot's is no reason to wait for it forever.
    odd = {"added": {"x": {"kind": "shot", "slot": "a", "after": "a", "through": True}}}
    assert "x" in items(await run(odd, program(body), slots=slots))
    # Its shot taken out, it goes too.
    gone = await run({"added": {"top": {"kind": "layer", "slot": "logo", "over": "b"}}, "overrides": {"b": {"hidden": True}}}, program(body), slots=slots)
    assert "top" not in items(gone)


async def test_a_track_is_silent_a_card_has_another_color_and_a_swapped_shot_no_old_name():
    slots = {**SLOTS, "a": {"kind": "clip", "takes": [*SLOTS["a"]["takes"], {**take("t3", 77), "by_hand": True}]}}
    body = """
        p.shot("sack", "a", src=(0, 2), label="Sack race")
        p.card("end", dur=2, color="#000000")
        p.audio("line", "b", at=0.5, src=(0, 1))
        p.music("bed", "m")
    """
    edits = {"takes": {"a": "t3"}, "overrides": {"line": {"mute": True}, "end": {"color": "#ffe14d"}}}
    tl = await run(edits, program(body), slots=slots)
    it = items(tl)
    assert (it["sack"]["label"], it["end"]["color"], it["line"]["mute"]) == ("Shot 1", "#FFE14D", True)
    # Nothing is heard there, so the music does not go down for it.
    assert not any(p["db"] < 0 for p in it["bed"]["envelope"])
    assert items(await run({}, program(body), slots=slots))["sack"]["label"] == "Sack race"
