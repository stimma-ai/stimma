"""A part whose words describe what to write there instead of naming the thing itself
(<yoga outfit or knit bodysuit but not purple>): the reader's "brief", the writer keeping none of
its words, and a variant that copies the description being dropped."""

import dataclasses
import json

from prompt_programs import reader
from prompt_programs import variants as V
from prompt_programs.slots import parse

from test_prompt_program_variants import _fenced, slot_of, turn_of
from test_slots_reader import FakeModel, PORCH_PROMPT, PORCH_READING, _use, profile, ready  # noqa: F401

PROMPT = "a woman stretching on a mat in a sunlit studio, wearing a <yoga outfit or knit bodysuit but not purple>"
WORDS = "yoga outfit or knit bodysuit but not purple"
BRIEF = {"n": 1, "kind": "free", "label": "Outfit", "lead": ", wearing a", "names": "kind", "category": "outfit",
         "brief": True, "free": {"about": "what she wears", "lists": []}}


async def _read(prompt, reading, mode=None, **changes):
    model = FakeModel(json.dumps({"slots": [{**reading, **changes}]}))
    got = await reader.read_part(parse(prompt), "slot", 1, ask=model, project_id=None, model="m",
                                 **({"mode": mode} if mode else {}))
    return got, model


def test_the_reader_is_asked_whether_a_part_is_a_description():
    text = reader.system_text()
    assert "- brief: true only when the part's words are not words to show" in text
    assert '"yoga outfit or knit bodysuit"' in text and '"tight outfit"' in text


async def test_a_brief_reading_has_no_category_one_thing_or_kind_of():
    got, model = await _read(PROMPT, BRIEF)
    assert len(model.asked) == 1 and got["brief"] is True and got["category"] == "" and "names" not in got
    got, _ = await _read(PROMPT, BRIEF, names="one", kind_of="outfit")
    assert got["brief"] is True and "names" not in got and "kind_of" not in got
    for slip in (False, None, "no", 1):
        got, _ = await _read(PROMPT, BRIEF, brief=slip)
        assert "brief" not in got and got["category"] == "outfit"   # a slip reads as words to show, as before


async def test_the_users_own_flesh_it_out_stands_over_brief():
    got, _ = await _read(PROMPT, BRIEF, mode="one")
    assert "brief" not in got and got["names"] == "one"


def test_a_brief_keeps_none_of_its_words_and_the_writer_is_told_to_write_from_it():
    sl = dataclasses.replace(slot_of(PROMPT, category="outfit"), brief=True)
    assert slot_of(PROMPT, category="outfit").keep() == ["yoga", "or knit bodysuit but not purple"]   # what broke
    assert sl.keep() == [] and V.slot_keep(WORDS, category="outfit", brief=True) == []
    text = V.messages(sl, V.Drawn([V.Spec()], []), V.Seeds())[-1]["content"]
    assert "the user's description of what goes here, not words to show" in text
    assert "contains exactly" not in text and "Category word" not in text


def test_a_variant_that_copies_the_description_is_dropped():
    sl = dataclasses.replace(slot_of(PROMPT, category="outfit"), brief=True)
    reply = _fenced([{"n": 1, "text": "sage green ribbed knit bodysuit with long sleeves", "idea": ""},
                     {"n": 2, "text": "charcoal cropped yoga top and high-waisted leggings", "idea": ""},
                     {"n": 3, "text": f"soft {WORDS}", "idea": ""}])

    async def ask(*a, **k):
        return reply
    t = turn_of(sl, V.Seeds(), 3, ask=ask, drawn=V.Drawn([V.Spec()] * 3, []))
    assert [v["text"] for v in t.variants] == ["sage green ribbed knit bodysuit with long sleeves",
                                               "charcoal cropped yoga top and high-waisted leggings"]
    assert t.dropped["copies the description"] == 1


async def test_a_prepared_brief_slot_is_written_from_its_words(profile, monkeypatch):  # noqa: F811
    from prompt_programs import variant_pools as P
    porch = json.loads(json.dumps(PORCH_READING))
    porch["slots"][1] = {"n": 2, "kind": "free", "label": "Pet", "lead": " with his", "category": "pet", "brief": True,
                         "free": {"about": "his pet", "lists": ["animal.species"]}}
    _use(monkeypatch, FakeModel(json.dumps(porch)))
    entry = await ready(PORCH_PROMPT, profile)
    pet = next(s for s in entry["slots"] if s["n"] == 2)
    assert pet.get("brief") and pet["category"] == ""
    man = next(s for s in entry["slots"] if s["n"] == 1)
    assert not man.get("brief")
    asked = [c for c in P.ASK.calls if c["words"] == "pet"]
    assert asked and all("the user's description of what goes here" in c["first"] for c in asked)
