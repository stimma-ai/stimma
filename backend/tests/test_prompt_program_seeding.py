"""What a slot's variants are seeded from (prompt_programs/seeding.py): the plan a reading makes,
and the writer's seeds from its narrowed plan. Plain data; no model."""

from __future__ import annotations

import pytest

from prompt_programs import variants as V
from prompt_programs.seeding import ReadingError, plan, seeds_of
from prompt_programs.vocab import vocabulary


def roles(p):
    return [(b["role"], b["list"], b["phrase"]) for b in p["banks"]]


def test_a_person_seeds_descent_gender_age_and_their_look():
    p = plan({"kind": "person", "person": {"noun": "man", "presentation": "masculine",
                                           "stated": {"age": "elderly", "descent": "African"},
                                           "outfit": "person.outfit.casual"}}, "elderly African man")
    got = roles(p)
    assert got[:3] == [("descent", "person.ethnicity", "African"), ("gender", "person.gender", "elderly African man"),
                       ("age", V.AGE, "elderly African man")]
    assert next(b for b in p["banks"] if b["role"] == "age")["age"] is True
    ideas = [lid for role, lid, _ in got if role == "idea"]
    assert "person.facial_hair" in ideas and "person.outfit.casual" in ideas
    assert p["stated_descent"] is True


def test_a_person_whose_clothes_are_said_or_another_slot_gets_no_outfit():
    for person in ({"clothes_part": {"n": 2, "words": "kimono"}}, {"clothes": "in a red raincoat"}):
        p = plan({"kind": "person", "person": {"noun": "woman", "presentation": "feminine",
                                               "outfit": "person.outfit.casual", **person}}, "woman")
        assert not any(b["list"].startswith("person.outfit") for b in p["banks"])
    p = plan({"kind": "person", "person": {"noun": "woman", "presentation": "feminine"}}, "woman")
    assert "person.facial_hair" not in [b["list"] for b in p["banks"]]   # facial hair only for a masculine person


def test_a_stated_age_joins_the_words_it_narrows_by():
    p = plan({"kind": "person", "person": {"noun": "woman", "stated": {"age": "in her 40s"}}}, "woman")
    assert next(b for b in p["banks"] if b["role"] == "age")["phrase"] == "in her 40s, woman"
    p = plan({"kind": "person", "person": {"noun": "woman", "stated": {"age": "young"}}}, "young woman")
    assert next(b for b in p["banks"] if b["role"] == "age")["phrase"] == "young woman"


def test_a_list_slot_is_one_list_with_a_core_and_a_light_its_ideas():
    p = plan({"kind": "list", "list": {"list": "camera.angle", "about": "the angle"}}, "selfie camera angle")
    assert roles(p) == [("core", "camera.angle", "selfie camera angle")]
    p = plan({"kind": "light", "light": {"list": "lighting.natural", "examples": []}}, "light")
    assert roles(p) == [("core", "lighting.natural", "light")]   # each variant builds on one look of light
    assert p["banks"][0]["scene"] is True   # narrowed in the scene, not by the word "light" alone
    # a light naming no list is the scene list: light described as light, no fixtures
    assert roles(plan({"kind": "light", "light": {"list": ""}}, "light")) == [("core", "lighting.scene", "light")]


def test_a_camera_an_animal_and_a_free_slot_seed_ideas():
    p = plan({"kind": "camera", "camera": {"vary": ["shot_size", "lens"]}}, "camera")
    # a whole camera: its kind of photo and its light per variant, read in the scene, beside ideas
    # from what varies, the lenses only those that keep the background in focus
    assert roles(p) == [("each", "camera.genre", "camera"), ("idea", "camera.shot_size", ""), ("idea", "camera.lens", ""),
                        ("each", "lighting.scene", "camera")]
    assert [b.get("scene") for b in p["banks"]] == [True, None, None, True]
    assert [b.get("where") for b in p["banks"]] == [None, None, {"focus": "deep"}, None]
    p = plan({"kind": "animal", "animal": {"noun": "pet", "vary": ["species", "life_stage"], "type": "pet",
                                           "stated": {}}}, "pet")
    assert [b["list"] for b in p["banks"]] == ["animal.species", "animal.life_stage"]
    assert p["banks"][0]["where"] == {"kind": "pet"}
    p = plan({"kind": "free", "free": {"kinds": ["den"], "lists": ["interior_space.room", "no.such.list"]}}, "room")
    assert roles(p) == [("idea", "interior_space.room", "room")]   # narrowed by its words like any list
    p = plan({"kind": "free", "free": {"about": "a sports car", "lists": ["vehicle.road_vehicle"]}}, "sports car")
    assert roles(p) == [("idea", "vehicle.road_vehicle", "sports car")] and p["banks"][0]["about"] == "a sports car"


def test_a_reading_naming_no_list_is_an_error():
    with pytest.raises(ReadingError):
        plan({"kind": "list", "list": {"list": "no.such.list"}}, "thing")
    with pytest.raises(ReadingError):
        plan({"kind": "robot"}, "thing")


def test_seeds_from_a_narrowed_plan():
    record = {"kind": "person", "stated_descent": True, "minor": ["9-year-old"],
              "banks": [{"role": "descent", "list": "person.ethnicity", "narrowed": ["Nigerian", "Ghanaian"]},
                        {"role": "gender", "list": "person.gender", "narrowed": ["woman", "trans woman"]},
                        {"role": "age", "list": V.AGE, "narrowed": None, "failed": True},
                        {"role": "idea", "list": "person.makeup", "narrowed": None}]}
    s = seeds_of(record)
    assert s.descent.texts() == ["Nigerian", "Ghanaian"] and s.gender.texts() == ["woman"]   # opt-in beside woman: not asked
    assert s.age is None and s.minor == ("9-year-old",)   # a failed age seeds nothing; the list's age still counts
    adult = {v.text for v in vocabulary().get("person.makeup").values if v.adult_only}
    assert not set(s.ideas[0].texts()) & adult
    core = seeds_of({"kind": "list", "banks": [{"role": "core", "list": "clothing.top", "narrowed": None}]})
    assert core.core is not None and core.ideas == ()
    dropped = seeds_of({"kind": "list", "banks": [{"role": "core", "list": "camera.angle", "narrowed": []}]})
    assert dropped.core is None and dropped.ideas == ()


def person(**kw):
    return {"kind": "person", "person": {"noun": kw.pop("noun", "couple"), "presentation": "", "stated": {},
                                         "vary": ["age", "descent", "build", "hair", "hair_color"],
                                         "outfit": "person.outfit.casual", **kw}}


def test_a_couple_draws_who_they_are_one_heritage_and_one_age():
    p = plan(person(people="couple"), "couple")
    got = roles(p)
    assert ("descent", "person.ethnicity", "") in got and ("gender", "person.couple", "couple") in got
    assert ("age", V.AGE, "couple") in got
    assert p["people"] == "couple"
    rec = {"kind": "person", "banks": [{**b, "narrowed": None} for b in p["banks"]], "people": "couple"}
    seeds = seeds_of(rec)
    assert seeds.second == 0.15 and seeds.room == 45 and seeds.who_label == "who" and seeds.gender.list_id == "person.couple"
    assert dict(seeds.gender.values) == {"a man and a woman": 0.9, "two women": 0.05, "two men": 0.05}


def test_a_family_shares_a_heritage_and_a_group_draws_no_one_look():
    fam = roles(plan(person(noun="family", people="family"), "family"))
    assert [r for r, *_ in fam if r != "idea"] == ["descent"]   # no single gender or age forced on them
    grp = plan(person(noun="friends", people="group"), "three friends")
    assert grp["banks"] == []   # no descent, gender, age or one look for all of them: the writer varies them


def test_a_sort_of_being_without_a_heritage_list_draws_no_descent():
    p = plan(person(noun="elf", being="other"), "elf warrior")
    assert "descent" not in [b["role"] for b in p["banks"]]
    assert "gender" in [b["role"] for b in p["banks"]]


def test_what_a_person_wears_and_their_hairstyle_are_narrowed_in_the_scene():
    p = plan(person(noun="farmer", vary=["age", "descent", "hair", "hairstyle"]), "farmer")
    outfit = next(b for b in p["banks"] if b["list"] == "person.outfit.casual")
    assert outfit["phrase"] == "farmer" and outfit["scene"] is True
    style = next(b for b in p["banks"] if b["list"] == "person.hairstyle")
    assert style["phrase"] == "farmer" and style["scene"] is True
    # only the details the reading varies: no hairstyle unless it says so, no build here
    lists = [b["list"] for b in plan(person(noun="farmer", vary=["age", "descent", "hair"]), "farmer")["banks"]]
    assert "person.hairstyle" not in lists and "person.build" not in lists and "person.hair_length" in lists


def _person(**got):
    base = {"noun": "woman", "presentation": "feminine", "vary": ["age", "descent", "build", "hair", "hair_texture", "hair_color"]}
    return plan({"kind": "person", "person": {**base, **got}}, "woman")


def test_a_stated_look_draws_no_seed_but_age_and_descent_narrow_as_before():
    p = _person(stated={"hair": "long", "hair_color": "pink", "build": "slim", "age": "young", "descent": "Korean"})
    ideas = [b["list"] for b in p["banks"] if b["role"] == "idea"]
    assert not {"person.hair_length", "person.hair_color", "person.build"} & set(ideas)
    assert ("descent", "person.ethnicity", "Korean") in roles(p) and p["stated_descent"] is True
    assert next(b for b in p["banks"] if b["role"] == "age")["phrase"] == "young, woman"
    assert p["answers"]["stated_hair"] == "long" and p["answers"]["stated_build"] == "slim"


def test_any_stated_hair_detail_draws_no_hair_seed_and_drops_the_hair_aspect():
    # "long red hair" in the prompt: a hairstyle or texture seed beside it could only contradict it
    p = _person(vary=["age", "descent", "build", "hair", "hair_texture", "hair_color", "hairstyle"],
                stated={"hair_color": "red"})
    ideas = [b["list"] for b in p["banks"] if b["role"] == "idea"]
    assert not {"person.hair_length", "person.hair_texture", "person.hair_color", "person.hairstyle"} & set(ideas)
    assert "person.build" in ideas   # the rest of their look still varies
    s = seeds_of({"kind": "person", "banks": p["banks"], "answers": p["answers"]})
    assert "hair and how it is worn" in s.dropped
    line = next(n for n in s.notes if n.startswith("The prompt already says how this person looks"))
    assert "write nothing more about it" in line


def test_a_person_whose_every_varied_detail_is_stated_still_draws_no_detail():
    # vary is never left empty: an empty list would draw every detail
    p = _person(vary=["hair", "build"], stated={"hair": "long", "build": "slim"})
    assert not [b for b in p["banks"] if b["role"] == "idea" and not b["list"].startswith("person.outfit")]


def test_stated_skin_with_no_stated_descent_narrows_the_heritage_list():
    p = _person(stated={"skin": "pale skin"})
    assert ("descent", "person.ethnicity", "pale skin") in roles(p)
    assert p["stated_descent"] is False   # the heritage is narrowed by the skin, never named by it
    p = _person(stated={"skin": "pale skin", "descent": "Irish"})
    assert ("descent", "person.ethnicity", "Irish") in roles(p) and p["stated_descent"] is True


def test_a_stated_build_or_hairstyle_drops_its_aspect_and_the_writer_is_told_the_stated_looks():
    p = _person(stated={"hair": "long", "hair_color": "pink", "build": "slim", "hairstyle": "braided"})
    s = seeds_of({"kind": "person", "banks": p["banks"], "answers": p["answers"]})
    assert {"build", "hair and how it is worn"} <= set(s.dropped)
    line = next(n for n in s.notes if n.startswith("The prompt already says how this person looks"))
    assert line.startswith('The prompt already says how this person looks: hair length "long"; hair color "pink"; '
                           'build "slim"; hairstyle "braided". Every variant keeps all of that')
    assert line.endswith("and spend the words on the rest of how they look.")
    plain = seeds_of({"kind": "person", "banks": _person()["banks"], "answers": _person()["answers"]})
    assert not any("already says how this person looks" in n for n in plain.notes)
    assert "build" not in plain.dropped and "hair and how it is worn" not in plain.dropped
    one = seeds_of({"kind": "person", "banks": [], "answers": p["answers"], "one": True})
    assert not any("already says how this person looks" in n for n in one.notes)   # one specific someone: no seeds, no line


def test_contexts_includes_full_multiline_prompt_and_comments():
    from prompt_programs.seeding import _contexts

    prompt = "# snowy night in Hokkaido\nA <young woman> waits by the station.\nHeavy snow falls onto her winter boots."
    entry = {
        "prompt": prompt,
        "segments": [{"kind": "comment", "text": "# snowy night in Hokkaido"}],
        "slots": [{"id": "s1", "words": "young woman", "line": 2}],
    }
    ctx = _contexts(entry)["s1"]
    assert "# snowy night in Hokkaido" in ctx
    assert "A <young woman> waits by the station." in ctx
    assert "Heavy snow falls onto her winter boots." in ctx

    # With seen: uses notes, line, and rest (or read_rest when preserved through a kept edit).
    entry_seen = {
        "prompt": prompt,
        "segments": [],
        "slots": [{"id": "s1", "words": "young woman", "line": 2,
                   "seen": {"notes": ["# snowy night"], "line": "A <young woman> waits.",
                            "rest": "edited later line", "read_rest": "Heavy snow falls."}}],
    }
    ctx_seen = _contexts(entry_seen)["s1"]
    assert "# snowy night" in ctx_seen and "A <young woman> waits." in ctx_seen and "Heavy snow falls." in ctx_seen
    assert "edited later line" not in ctx_seen


async def test_narrow_seeds_passes_full_prompt_to_scene_banks_and_scene_givers(monkeypatch):
    from prompt_programs import ages as A
    from prompt_programs import narrow, seeding

    seen_calls = []

    async def fake_subset(leaf, phrase, cache, ask, project_id, about="", prompt="", scene=False):
        seen_calls.append((leaf.id, phrase, prompt, scene))
        return [v.text for v in leaf.values[:3]]

    async def fake_age(*a, **kw):
        return "adult"

    monkeypatch.setattr(narrow, "subset", fake_subset)
    monkeypatch.setattr(A, "reading", fake_age)

    prompt = "# winter gala\nA <young woman> smiles.\nSnow falls outside the grand ballroom."
    reading = {"n": 1, "kind": "person", "label": "Young woman", "lead": "A", "category": "",
               "person": {"noun": "woman", "presentation": "feminine", "stated": {"age": "young"},
                          "vary": ["age", "descent", "hair"], "outfit": "person.outfit.casual",
                          "people": "one", "being": "human"}}
    entry = {"prompt": prompt, "segments": [{"kind": "comment", "text": "# winter gala"}],
             "slots": [{"id": "s1", "n": 1, "words": "young woman", "state": "ready", "line": 2}],
             "readings": {"slots": [reading]}, "lists": []}
    await seeding.narrow_seeds(entry, None, object())

    outfit_call = next(c for c in seen_calls if c[0] == "person.outfit.casual")
    assert outfit_call[3] is True
    assert "# winter gala" in outfit_call[2] and "Snow falls outside the grand ballroom." in outfit_call[2]
    giver_calls = [c for c in seen_calls if c[0] != "person.outfit.casual" and "Snow falls outside the grand ballroom." in c[1]]
    assert giver_calls   # _scene_givers receive the full multi-line prompt as phrase
