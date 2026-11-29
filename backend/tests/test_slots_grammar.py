"""The slot grammar, against the case file the frontend tests read too."""

import json
from pathlib import Path

import pytest

import prompt_pipeline as pp
from prompt_programs import reader
from prompt_programs.slots import compose, find_slots, parse, parse_slot_inner, raw_spans, unwrap_slots
from prompt_programs.variants import Slot

CASES = json.loads((Path(__file__).parent / "../../frontend/src/utils/slotGrammar.cases.json").read_text("utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["text"][:40] for c in CASES])
def test_case_file(case):
    assert [list(s) for s in find_slots(case["text"])] == case["slots"]


def test_parse_cuts_the_prompt_in_order():
    prompt = "# she visits him\nan <elderly African man> on a porch, {summer|autumn} evening, with his <pet>"
    parsed = parse(prompt)
    assert "".join(s.text for s in parsed.segments) == prompt
    assert [s.kind for s in parsed.segments] == ["comment", "text", "slot", "text", "list", "text", "slot"]
    first, pet = parsed.slots()
    assert first.words == "elderly African man" and first.line == 2
    assert prompt[first.span[0]:first.span[1]] == "<elderly African man>"
    assert pet.words == "pet"
    assert parsed.lists()[0].items == ["summer", "autumn"]
    assert parsed.varies()
    assert not parse("a plain prompt\n# with a <note>").varies()


def test_unwrap_leaves_what_is_not_a_slot():
    assert unwrap_slots("a <young man> [x <y z>] {<a b>|c} <d>hi</d>") == "a young man [x <y z>] {<a b>|c} <d>hi</d>"
    assert unwrap_slots("a < dress > and <subject 1: young woman in a coat>") == "a dress and young woman in a coat"


def test_final_prompt_uses_a_slot_as_written():
    assert pp.process_final_prompt("dorm room with a <young man>, <d>hi</d> <lora:x:0.8>") == (
        "dorm room with a young man, <d>hi</d> <lora:x:0.8>")
    assert pp.process_final_prompt("[a <b c> d] and <e f>") == "a <b c> d and e f"
    assert pp.process_final_prompt("<subject 1: young woman> in < red coat > <https://example.com>") == (
        "young woman in red coat <https://example.com>")


def test_parse_slot_inner_trims_and_extracts_optional_label():
    assert parse_slot_inner(" dress ") == ("", "dress")
    assert parse_slot_inner("subject 1: young woman in a coat") == ("subject 1", "young woman in a coat")
    assert parse_slot_inner("  hero : tall knight  ") == ("hero", "tall knight")
    # Digit:digit times/ratios are not treated as labels
    assert parse_slot_inner("at 10:30 pm") == ("", "at 10:30 pm")
    assert parse_slot_inner("aspect 16:9 frame") == ("", "aspect 16:9 frame")
    # Prefix longer than 28 chars or rest shorter than 2 chars stays unlabeled
    long_prefix = "a" * 29 + ": young woman"
    assert parse_slot_inner(long_prefix) == ("", long_prefix)
    assert parse_slot_inner("tag: x") == ("", "tag: x")


def test_labeled_slot_strips_label_from_words_reader_writer_and_keeps_label_on_slot():
    prompt = "<subject 1: young woman in a coat> talking to <subject 2: young woman in a coat>"
    parsed = parse(prompt)
    s1, s2 = parsed.slots()
    assert (s1.label, s1.words) == ("subject 1", "young woman in a coat")
    assert (s2.label, s2.words) == ("subject 2", "young woman in a coat")
    # Reader sees clean words without the user label prefix
    assert reader.numbered(parsed) == "⟨1: young woman in a coat⟩ talking to ⟨2: young woman in a coat⟩"
    # Compose preserves user-given label both before and after reading lands
    reading = {
        1: {"n": 1, "kind": "free", "label": "Young woman", "lead": "", "free": {"about": "a woman", "lists": []}},
        2: {"n": 2, "kind": "free", "label": "Young woman", "lead": "", "free": {"about": "a woman", "lists": []}},
    }
    entry = compose(parsed, reading)
    assert [s["label"] for s in entry["slots"]] == ["subject 1", "subject 2"]
    assert [c["label"] for c in entry["choices"]] == ["subject 1", "subject 2"]
    assert [s["words"] for s in entry["slots"]] == ["young woman in a coat", "young woman in a coat"]
    assert raw_spans(prompt, entry) == [((0, 34), 1), ((46, 80), 1)]
    # Slot.keep() and Slot.marked() never emit "subject 1:"
    sl = Slot(words=s1.words, prompt=prompt, span=s1.span, kind="person")
    assert all("subject" not in chunk for chunk in sl.keep())
    assert "⟦young woman in a coat⟧" in sl.marked() and "subject 1:" not in sl.marked()


def test_slot_length_limit_is_200_chars():
    exact_200 = "<" + ("a" * 200) + ">"
    over_201 = "<" + ("a" * 201) + ">"
    assert find_slots(exact_200) == [(0, 202)]
    assert find_slots(over_201) == []
