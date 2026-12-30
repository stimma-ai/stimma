"""A person slot's stated age holds in a Fluent session: "cute 24yo woman" is 24 in its picker and
its seeds, never any adult age. The age reading gives each person's years beside their stage
(prompt_programs/ages.py YEARS_RULES), in the parse turn or its fallback batch."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest

from prompt_programs import ages, seeding, session as fluent_session, slots as pp_slots
from prompt_programs.store import ProgramStore
from prompt_programs.variants import age_years

CAFE = "a <{}> reading in a cafe"


def person(noun: str, age: str = "") -> Dict[str, Any]:
    return {"kind": "person", "label": noun, "names": "kind", "lead": "a",
            "person": {"noun": noun, "presentation": "feminine", "stated": {"age": age} if age else {},
                       "vary": ["descent", "hair"]}}


def reply(slot: Dict[str, Any], stage: str = "adult", **years: Any) -> Dict[str, Any]:
    return {"slots": {"s1": slot}, "lists": {}, "ages": {"anyone": stage, "slots": {"s1": stage}, **years},
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [], "face_described": False,
                        "light_stated": False, "setting_stated": True, "setting_after": "", "time_stated": False}}


@pytest.fixture
def session(tmp_path, monkeypatch):
    """prepare(prompt) against scripted parse replies; returns the slot's record. `asked`: the turns sent."""
    from prompt_programs import program

    replies: List[Dict[str, Any]] = []
    asked: List[str] = []

    async def live(*_a, **_kw):
        return "chat:7"

    async def is_live(_scope, sid, **_kw):
        return sid == "chat:7"

    async def ask_parent(_scope, messages, **_kw):
        asked.append(messages[-1]["content"])
        return json.dumps(replies.pop(0))

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(program, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(fluent_session, "live_session_id", live)
    monkeypatch.setattr(fluent_session, "is_session_live", is_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:7")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:7")
    monkeypatch.setattr(fluent_session, "ask_parent", ask_parent)

    async def prepare(prompt: str, *scripted: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
        replies[:] = scripted
        entry = None
        for start in [True] + [False] * 100:
            entry = await pp_slots.prepare(prompt, scope_key=str(tmp_path), profile_id="default", session_id="chat:7",
                                           start=start, **kw)
            if entry and not entry.get("reading"):
                break
            await asyncio.sleep(0.01)
        assert entry and not entry.get("reading") and not replies
        return entry["seeds"][entry["slots"][0]["id"]]

    prepare.asked = asked
    return prepare


def offered(record: Dict[str, Any]) -> List[int]:
    return sorted(age_years(a) for band in seeding.age_choices(record).values() for a in band)


async def test_a_stated_age_is_the_only_age_offered(session):
    record = await session(CAFE.format("cute 24yo woman"), reply(person("woman", "24yo"), years={"s1": [24, 24]}))
    assert offered(record) == [24]
    seeds = seeding.seeds_of(record)
    assert seeds.age is None   # the words carry it: no second age beside them
    assert seeds.age_fits == ("24-year-old",)
    assert len(session.asked) == 1


async def test_years_the_reading_finds_outside_the_slot_hold_too(session):
    record = await session("a <woman>, 31 years old, in the rain", reply(person("woman"), years={"s1": [31, 31]}))
    assert offered(record) == [31]


async def test_an_open_age_is_still_every_adult_age_and_seeded(session):
    record = await session(CAFE.format("woman"), reply(person("woman"), years={"s1": None}))
    assert offered(record)[0] == 18 and offered(record)[-1] > 90
    assert seeding.seeds_of(record).age is not None


async def test_an_edit_that_states_an_age_narrows_it(session):
    await session(CAFE.format("woman"), reply(person("woman"), years={"s1": None}))
    edited = {"slots": {"s1": person("woman", "24yo")}, "ages": {"slots": {"s1": "adult"}, "years": {"s1": [24, 24]}}}
    record = await session(CAFE.format("cute 24yo woman"), edited)
    assert offered(record) == [24]
    assert '"years"' in session.asked[-1]   # the edit's turn asks for them


async def test_missing_years_are_asked_for_once_then_none_are_offered(session):
    bare = {"slots": {"s1": person("woman", "24yo")}}
    await session(CAFE.format("woman"), reply(person("woman"), years={"s1": None}))
    record = await session(CAFE.format("24yo woman"), bare, {"ages": {"years": {"s1": [24, 24]}}})
    assert offered(record) == [24]
    assert "24yo" in session.asked[-1] and '"years"' in session.asked[-1]
    bare = {"slots": {"s1": person("woman", "61yo")}}
    record = await session(CAFE.format("61yo woman"), bare, bare)   # not 24 from before, and not any adult
    assert offered(record) == []
    assert seeding.seeds_of(record).age is None


async def test_open_years_for_a_stated_age_are_no_answer(session):
    vague = reply(person("woman", "24yo"), years={"s1": None})
    record = await session(CAFE.format("24yo woman"), vague, {"ages": {"years": {"s1": [24, 24]}}})
    assert offered(record) == [24]
    vague = reply(person("woman", "61yo"), years={"s1": None})
    assert offered(await session(CAFE.format("61yo woman"), vague, vague)) == []


@pytest.mark.parametrize("copied", ["", "31 years old"])   # the reading may quote the age from outside the slot
async def test_an_age_said_outside_the_slot_is_read_again_on_every_edit(session, copied):
    await session("a <woman>, 31 years old", reply(person("woman", copied), years={"s1": [31, 31]}))
    record = await session("a <woman>, 64 years old", {"ages": {"years": {"s1": [64, 64]}}})
    assert offered(record) == [64]
    assert len(session.asked) == 2 and '"years": {"s1": [from, to]}' in session.asked[-1]
    record = await session("a <woman>, 45 years old", {}, {"ages": {"years": {"s1": []}}})   # not 64 from before, and not any adult
    assert offered(record) == []
    record = await session("a <woman> in the rain", {"slots": {"s1": person("woman")}, "ages": {"years": {"s1": None}}})
    assert len(offered(record)) > 80
    await session("a <woman> in the snow", {})   # open again: nothing more to ask for
    assert len(session.asked) == 6


async def test_a_childs_stated_age_is_theirs_and_years_never_cross_the_stage(session):
    child = reply(person("girl", "10-year-old"), "child", years={"s1": [10, 10]})
    assert offered(await session("a <10-year-old girl> flying a kite", child)) == [10]
    grown = reply(person("woman", "young"), years={"s1": [15, 22]})
    record = await session("a <young woman> at a bar", grown)
    assert offered(record) == [18, 19, 20, 21, 22]


@pytest.mark.parametrize("first", [{}, {"ages": {"years": {"s1": None}}}])
async def test_removing_an_age_the_reading_quoted_opens_it_again(session, first):
    await session("a <woman>, 31 years old", reply(person("woman", "31 years old"), years={"s1": [31, 31]}))
    opened = {"ages": {"years": {"s1": None}}}
    whole = {"slots": {"s1": person("woman")}, **opened}
    record = await session("a <woman>", first, whole)
    assert len(offered(record)) > 80
    assert "31 years old" in session.asked[-1] and "the whole `s1` slot again" in session.asked[-1]


async def test_an_age_added_outside_an_unchanged_slot_needs_its_years(session):
    await session("a <woman>", reply(person("woman")))   # no years given at all
    quoted = {"slots": {"s1": person("woman", "31 years old")}}
    aged = {"ages": {"years": {"s1": [31, 31]}}}
    assert offered(await session("a <woman>, 31 years old", quoted, aged)) == [31]
    assert offered(await session("a <woman>, 64 years old", quoted, quoted)) == []
    assert offered(await session("a <woman>, 45 years old", {"ages": {"years": {"s1": [45, 45]}}})) == [45]
    assert '"years": {"s1": [from, to]}' in session.asked[-1]


async def test_a_slot_left_unsure_is_asked_for_again_on_the_next_edit(session):
    await session("a <woman>, 31 years old", reply(person("woman", "31 years old"), years={"s1": [31, 31]}))
    opened = {"ages": {"years": {"s1": None}}}
    assert offered(await session("a <woman>", opened, opened)) == []   # the kept reading still says 31
    record = await session("a <woman> in the rain", {"slots": {"s1": person("woman")}, **opened})
    assert len(offered(record)) > 80
    assert '"years": {"s1": [from, to]}' in session.asked[-1]


@pytest.mark.parametrize("years", [None, [13, 13]])
async def test_a_childs_age_the_reading_did_not_give_offers_none_and_keeps_the_stage(session, years):
    child = reply(person("boy", "10-year-old"), "child", years={"s1": years})
    record = await session("a <10-year-old boy> flying a kite", child, *([child] if years is None else []))
    assert offered(record) == []
    seeds = seeding.seeds_of(record)
    assert seeds.age is None and max(age_years(a) for a in seeds.minor) == 12


async def test_the_fallback_batch_gives_years_and_keeps_them():
    async def ask(messages, _project_id=None, _max_tokens=0):
        assert '"years"' in messages[1]["content"]
        return json.dumps({"anyone": "adult", "people": {"a": "adult", "b": "adult"}, "years": {"a": [24, 24], "b": None}})

    cache = fluent_session.SessionCache({}, "years")
    people = {"a": "24yo woman", "b": "man"}
    for asker in (ask, None):   # asked, then from the cache alone
        years: Dict[str, Any] = {}
        await ages.reading_batch(people, "a 24yo woman and a man", cache, asker, years=years)
        assert years == {"a": [24, 24], "b": None}


def test_years_are_read_leniently_and_never_guessed():
    got = ages.parse_years({"a": [24, 24], "b": None, "c": 30, "d": [29, 18], "e": "young", "f": [1, 2, 3], "g": True})
    assert got == {"a": [24, 24], "b": None, "c": [30, 30], "d": [18, 29]}
