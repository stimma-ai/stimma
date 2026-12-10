"""The variant writer and its pools (prompt_programs/variants.py, variant_pools.py), with a fake chat model.

The fake writes what it is asked for: N variants, each the kept words with a few words added and
the variant's quoted descent, unless a test makes it slip. Nothing here calls a model.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections import Counter
from typing import Any, Dict, List, Optional

import pytest
from dataclasses import replace

from prompt_programs import variant_pools as P
from prompt_programs import variants as V
from prompt_programs.vocab import vocabulary

# --------------------------------------------------------------------------- the fake writer

ADJ = ["freckled", "tall", "lanky", "stocky", "wiry", "pale", "tanned", "curly-haired", "bald", "bearded", "gaunt",
       "broad", "petite", "silver-haired", "auburn", "dimpled", "angular", "round-faced", "sharp-jawed", "slender"]


def parse_request(messages: List[Dict[str, str]]) -> Dict[str, Any]:
    """What a session turn asks: its count, its first number, the slot's words and kept runs (from
    the first user turn), and this turn's seed lines by their place in the turn (1..n)."""
    first, user = messages[1]["content"], messages[-1]["content"]
    more = re.search(r"Write (\d+) more variants .*?numbered (\d+) to", user)
    n, a = (int(more.group(1)), int(more.group(2))) if more else (int(re.search(r"Write (\d+) variants\.", user).group(1)), 1)
    words = re.search(r'Marked part: "(.+)"\.', first).group(1)
    keep = re.search(r"Every variant contains exactly(?: these words)?: (.+)\.$", first, re.M)
    chunks = re.findall(r'"([^"]+)"', keep.group(1)) if keep else []
    seeds: Dict[int, str] = {}
    if "Seeds, one line per variant:" in user:
        for m in re.finditer(r"^(\d+)\. (.*)$", user.split("Seeds, one line per variant:")[1], re.M):
            seeds[int(m.group(1)) - a + 1] = re.sub(r'^(?:"[^"]+" )+who is ', "", m.group(2))   # less the kept words leading it
    return {"n": n, "a": a, "words": words, "chunks": chunks, "seeds": seeds, "user": user, "first": first,
            "log": messages, "system": messages[0]["content"], "more": bool(more)}


def reply_lines(items: List[Dict[str, Any]]) -> str:
    return "\n".join(json.dumps(it) for it in items)


class FakeWriter:
    """An `ask` that writes valid variants as whole replies (a provider that can't stream);
    `slips` decide per call what goes wrong."""

    def __init__(self, slips: Optional[List[str]] = None, prefix: str = ""):
        self.calls: List[Dict[str, Any]] = []
        self.slips = list(slips or [])
        self.prefix = prefix

    def reply(self, messages, max_tokens, temperature) -> str:
        req = parse_request(messages)
        self.calls.append({**req, "max_tokens": max_tokens, "temperature": temperature})
        slip = self.slips.pop(0) if self.slips else ""
        if slip == "raise":
            raise RuntimeError("the model is unreachable")
        if slip == "prose":
            return "Sure! Here are some variants you might like."
        if slip == "empty":
            return ""
        base = " ".join(req["chunks"]) or req["words"]
        out = []
        for i in range(1, req["n"] + 1):
            line = req["seeds"].get(i, "")
            d = re.match(r'"([^"]+)"', line)
            g = re.search(r'gender: "([^"]+)"', line)
            text = (f"{self.prefix}{ADJ[(i + len(self.calls)) % len(ADJ)]} {d.group(1) + ' ' if d else ''}"
                    f"{g.group(1) + ' ' if g else ''}{base} no{i}c{len(self.calls)}")
            if slip == "drop_words":
                text = f"{ADJ[i % len(ADJ)]} thing no{i}"
            if slip == "half" and 2 * i > req["n"]:
                text = "the"   # a fragment: dropped whatever the slot keeps
            out.append({"n": req["a"] + i - 1, "text": text, "idea": ""})
        return reply_lines(out)

    async def __call__(self, messages, project_id, max_tokens, temperature=0.8) -> str:
        return self.reply(messages, max_tokens, temperature)


class FakeStreamer(FakeWriter):
    """A FakeWriter that streams its reply in pieces of `size` characters, `delay` seconds apart
    (`hang`: after `hang` characters it sends nothing more, its connection held open;
    `first_delay`: seconds before the first piece)."""

    def __init__(self, *a: Any, size: int = 7, delay: float = 0.0, hang: Optional[int] = None,
                 first_delay: float = 0.0, **kw: Any):
        super().__init__(*a, **kw)
        self.size, self.delay, self.hang, self.first_delay = size, delay, hang, first_delay
        self.whole = 0

    async def __call__(self, messages, project_id, max_tokens, temperature=0.8) -> str:
        self.whole += 1
        return self.reply(messages, max_tokens, temperature)

    async def stream(self, messages, project_id, max_tokens, temperature=0.8):
        text = self.reply(messages, max_tokens, temperature)
        if self.first_delay:
            await asyncio.sleep(self.first_delay)
        for i in range(0, len(text), self.size):
            if self.hang is not None and i >= self.hang:
                await asyncio.sleep(3600)
            if self.delay:
                await asyncio.sleep(self.delay)
            yield text[i:i + self.size]


def run(coro):
    return asyncio.run(coro)


def slot_of(prompt: str, kind: str = "free", category: str = "", n: int = 1) -> V.Slot:
    spans = [m.span() for m in re.finditer(r"<([^<>]+)>", prompt)]
    a, b = spans[n - 1]
    return V.Slot(words=prompt[a + 1:b - 1], prompt=prompt, span=(a, b), kind=kind, category=category)


# --------------------------------------------------------------------------- words

def test_category_is_a_run_of_the_slots_own_words():
    assert V.valid_category("clothing slightly open in the front", "clothing") == "clothing"
    assert V.valid_category("selfie camera angle", "camera angle") == "camera angle"
    assert V.valid_category("lighting", "lighting") == "lighting"
    assert V.valid_category("selfie camera angle", "angle of the camera") == ""   # not a run of its words
    assert V.valid_category("dog", "animal") == ""
    # which words are the category is the reader's call, its kind's guidance aside: any run of the words
    assert V.valid_category("young person", "person", "person") == "person"
    assert V.valid_category("dog", None) == "" and V.valid_category("dog", "  ") == ""


def test_kept_chunks():
    assert V.kept_chunks("clothing slightly open in the front", "clothing") == ["slightly open in the front"]
    assert V.kept_chunks("selfie camera angle", "camera angle") == ["selfie"]
    assert V.kept_chunks("body type, slim to avg", "body type") == ["slim to avg"]
    assert V.kept_chunks("lighting", "lighting") == []
    # a leading article is the phrase's, not the user's words: "a woman" may become "a 40-year-old Welsh woman"
    assert V.kept_chunks("a woman") == ["woman"]
    assert V.kept_chunks("the old lighthouse", "lighthouse") == ["old"]
    assert V.kept_chunks("my dog") == ["my dog"] and V.kept_chunks("a") == ["a"]
    assert V.kept_chunks("a man in the hat") == ["man in the hat"]
    assert V.kept_chunks("dominant young woman", "") == ["dominant young woman"]


def test_has_run_is_structural_with_case_punctuation_and_hyphens_aside():
    assert V.has_run("A Slim-to-avg build", "slim to avg")
    assert V.has_run("tall, dominant young woman with a bob", "dominant young woman")
    assert not V.has_run("young dominant woman", "dominant young woman")
    assert not V.has_run("predominant young woman", "dominant young woman")


# --------------------------------------------------------------------------- repair and check

def test_repair_cuts_copied_context_markup_and_a_doubled_article():
    left, right = V.context_words("a kitchen, lit by <lighting>, phone photo", (18, 28))
    assert V.repair("lit by warm lamplight from a bedside lamp", left, right)[0] == "warm lamplight from a bedside lamp"
    prompt = "a cozy <room> with a crackling fireplace"
    left, right = V.context_words(prompt, (7, 13))
    text, did = V.repair("reading room with a crackling fireplace", left, right)
    assert text == "reading room" and "right" in did
    text, did = V.repair("sunlit room <material> walls", left, right)
    assert text == "sunlit room" and "markup" in did
    prompt = "a <couple> on a bench"
    left, right = V.context_words(prompt, (2, 10))
    text, did = V.repair("a young couple holding hands", left, right)
    assert text == "young couple holding hands" and "article" in did
    prompt = "two <women> kissing in a steamy shower"
    left, right = V.context_words(prompt, (4, 11))
    text, did = V.repair("two Somali women", left, right)   # one copied word before the slot
    assert text == "Somali women" and "left" in did


def test_repair_cuts_a_label_and_the_article_of_a_phrase_the_slot_heads():
    text, did = V.repair("dominant young woman: a tall Welsh woman", [], [], words="dominant young woman")
    assert text == "a tall Welsh woman" and did == ["label"]
    assert V.check(text, "dominant young woman", ["dominant young woman"], V.Spec()) == ""   # the writer's to decide
    prompt = "a cozy <room> with a crackling fireplace"
    assert V.article_before(prompt, (7, 13))
    assert V.article_before("taking a low quality cell phone <type of selfie>", (32, 48), "type of selfie")
    assert V.article_before("in her <outfit>", (7, 15), "outfit")
    assert not V.article_before("in her <a dress>", (7, 16), "a dress")   # the slot's words bring their own
    assert V.article_before("a man with <hat>", (11, 16), "hat")          # telegraphic, never "phone a selfie"
    assert not V.article_before("a kitchen, lit by <light>", (18, 25))
    left, right = V.context_words(prompt, (7, 13))
    assert V.repair("a living room with rugs", left, right, article=True)[0] == "living room with rugs"
    assert V.repair("a fedora", ["a", "man", "with"], [], article=False)[0] == "a fedora"


def test_check():
    """Form only: what a variant says is the writer's to decide, never a word match."""
    spec = V.Spec(descent="Korean")
    keep = ["dominant young woman"]
    w = "dominant young woman"
    assert V.check("Korean dominant young woman with a bob", w, keep, spec) == ""
    # a kept word reworded or left out, a descent or a gender unsaid: never a drop
    assert V.check("Korean young woman with a bob", w, keep, spec) == ""
    assert V.check("dominant young Thai woman with a bob", w, keep, spec) == ""
    assert V.check("dominant young woman with a bob", w, keep, V.Spec(descent="Korean", descent_required=True)) == ""
    assert V.check("dominant young woman with a bob", w, keep,
                   V.Spec(gender="trans woman", gender_needs=("trans",))) == ""
    assert V.check("Korean dominant young woman " + "very " * 31, w, keep, spec) == "too long"
    assert V.check("Dominant young woman", w, keep, V.Spec()) == "adds nothing"
    assert V.check("dominant young woman {red}", w, keep, V.Spec()) == "markup in text"
    assert V.check("", w, keep, V.Spec()) == "empty"
    assert V.check("the", w, keep, V.Spec()) == "fragment"
    assert V.check("a white cardigan slightly open in the front", "clothing slightly open in the front",
                   ["slightly open in the front"], V.Spec()) == ""
    # a part naming one specific thing still names it, possessive or not
    one = ["Golden Gate Bridge"]
    assert V.check("close-up of the Golden Gate Bridge's main suspension cables", "Golden Gate Bridge", one,
                   V.Spec(), exact=True) == ""
    assert V.check("a red suspension bridge in fog", "Golden Gate Bridge", one, V.Spec(), exact=True) == "words not kept"
    kings = ["King's Cross"]
    assert V.check("King's Cross at dusk", "King's Cross", kings, V.Spec(), exact=True) == ""
    assert V.check("King Cross at dusk", "King's Cross", kings, V.Spec(), exact=True) == "words not kept"
    assert V.check("Golden Gate Bridge's", "Golden Gate Bridge", one, V.Spec(), exact=True) == "adds nothing"
    assert V.check("Golden Gate Bridge's cables glinting", "Golden Gate Bridge", one, V.Spec(), exact=True, cut=True) == ""
    assert V.check("below the Golden Gate Bridge's", "Golden Gate Bridge", one, V.Spec(), exact=True, cut=True) == "fragment"
    # "a person" read with category "person" keeps no lone article
    assert V.kept_chunks("a person", "person") == [] and V.kept_chunks("a young person", "person") == ["young"]


# --------------------------------------------------------------------------- seeds

def test_descent_is_drawn_from_the_lists_distribution_and_never_echoed_whole():
    seeds = V.person_seeds()
    leaf = vocabulary().get("person.ethnicity")
    assert seeds.descent is not None and len(seeds.descent.values) == len(leaf.values)
    rng = random.Random(7)
    counts: Counter = Counter()
    for _ in range(500):
        counts.update(s.descent for s in V.draw_seeds(rng, seeds, 40).specs)
    total = sum(counts.values())
    weights = dict(seeds.descent.values)
    wsum = sum(weights.values())
    tv = 0.5 * sum(abs(counts[t] / total - w / wsum) for t, w in weights.items())
    assert tv < 0.04   # 20,000 draws over 105 values: chance alone gives about 0.03
    # the writer sees one descent per variant, not the list
    msg = V.messages(slot_of("a <person> in a kitchen", "person"), V.draw_seeds(random.Random(1), seeds, 10), seeds)
    shown = [v.text for v in leaf.values if f'"{v.text}"' in msg[1]["content"]]
    assert len(shown) <= 10


def test_gender_is_drawn_by_its_shares_and_narrowed_by_the_words():
    leaf = vocabulary().get("person.gender")
    assert [v.text for v in leaf.values] == ["woman", "man", "trans woman", "trans man", "non-binary person"]
    assert not leaf.listed   # never a slot's list
    n = 20000
    got = Counter(s.gender for s in V.draw_seeds(random.Random(3), V.person_seeds(), n).specs)
    # unasked, only woman and man, half each: trans and non-binary genders are opt-in
    assert set(got) == {"woman", "man"}
    assert abs(got["woman"] / n - 0.5) < 0.015 and abs(got["man"] / n - 0.5) < 0.015
    # an opt-in gender narrowed in beside woman or man ("woman" kept with "trans woman") is not asked for
    got = Counter(s.gender for s in V.draw_seeds(random.Random(3), V.person_seeds(gender=["woman", "trans woman"]), 200).specs)
    assert set(got) == {"woman"}
    got = Counter(s.gender for s in V.draw_seeds(random.Random(3), V.person_seeds(gender=[v.text for v in leaf.values]), 200).specs)
    assert set(got) == {"woman", "man"}
    # so for a child or a teenager
    for lid in ("person.gender_child", "person.gender_teen"):
        every = [v.text for v in vocabulary().get(lid).values]
        got = Counter(s.gender for s in V.draw_seeds(random.Random(3), V.person_seeds(gender=every, gender_list=lid), 200).specs)
        assert len(got) == 2
    # words that ask for one draw it
    for t in ("trans woman", "trans man", "non-binary person"):
        got = Counter(s.gender for s in V.draw_seeds(random.Random(3), V.person_seeds(gender=[t]), 50).specs)
        assert set(got) == {t}
    # the writer is told it per variant
    s = V.person_seeds().pinned(V.Pins(gender=("non-binary person",)))
    msg = V.messages(slot_of("a <person> in a kitchen", "person"), V.draw_seeds(random.Random(1), s, 3), s)[1]["content"]
    assert 'gender: non-binary' in msg and 'gender: "non-binary"' not in msg   # unquoted: said in the writer's own words


def test_a_stated_single_descent_needs_no_seed_but_a_narrowed_one_does():
    assert V.person_seeds(descent=["Korean"], stated_descent=True).descent is None
    s = V.person_seeds(descent=["Nigerian", "Ghanaian", "Kenyan"], stated_descent=True)
    assert set(s.descent.texts()) == {"Nigerian", "Ghanaian", "Kenyan"}


def test_no_age_under_18_is_seeded_unasked():
    adults = [v.text for v in vocabulary().get(V.AGE).values if not v.opt_in]   # "person" narrowed: every adult
    seeds = V.person_seeds(ages=adults)
    assert seeds.minor == ()
    ages = {s.age for s in V.draw_seeds(random.Random(5), seeds, 4000).specs}
    young = {v.text for v in vocabulary().get(V.AGE).values if v.minor}
    assert ages and not ages & young
    # before the age narrowing lands, no age is seeded at all (an unnarrowed one would fight "young")
    assert V.person_seeds().age is None
    assert {s.age for s in V.draw_seeds(random.Random(5), V.person_seeds(), 50).specs} == {""}


def test_a_person_who_may_be_a_minor_gets_no_adult_only_seed_and_the_writer_is_told():
    makeup = vocabulary().get("person.makeup")
    adult = {v.text for v in makeup.values if v.adult_only}
    assert adult
    seeds = V.person_seeds(ages=["8-year-old", "9-year-old", "10-year-old"], ideas=[("person.makeup", None)])
    assert seeds.minor == ("8-year-old", "9-year-old", "10-year-old")
    assert not set(seeds.ideas[0].texts()) & adult
    # the age is on the seed line the writer follows, so a child is never written as a grown-up
    drawn = V.draw_seeds(random.Random(1), seeds, 5)
    assert seeds.age is not None and all(s.age in seeds.minor and f"age: {s.age}" in s.line() for s in drawn.specs)
    msg = V.messages(slot_of("a <little girl> at the beach", "person"), drawn, seeds)
    assert "under 18 (8, 9 or 10 years old)" in msg[1]["content"] and "never a woman or a man" in msg[1]["content"]
    # an adult keeps every value; the rule about who is an adult is always said
    adult_seeds = V.person_seeds(ideas=[("person.makeup", None)])
    assert adult <= set(adult_seeds.ideas[0].texts())
    assert '"a girl" or "a boy" alone is a young adult' in V.system_text()
    # a list slot about a child: the same
    child_list = V.list_seeds([("person.makeup", None)], minor=("9-year-old",))
    assert not set(child_list.ideas[0].texts()) & adult


def test_values_held_for_a_setting_are_no_seeds_unless_the_prompt_states_it():
    leaf = vocabulary().get("lighting.natural")
    outdoor_only = {v.text for v in leaf.values if "space" in leaf.needs(v.text)}
    assert outdoor_only
    held = V.bank("lighting.natural")
    assert held is not None and not set(held.texts()) & outdoor_only
    stated = V.bank("lighting.natural", stated={"space": ["outdoor"]})
    assert set(stated.texts()) & outdoor_only
    # the slot's words picking them out (a smaller narrowing) ask for them
    asked = V.bank("lighting.natural", ["overcast daylight", "soft natural light"])
    assert "overcast daylight" in asked.texts()


def test_opt_in_values_are_seeds_only_when_narrowing_asks():
    leaf = vocabulary().get("camera.selfie")   # framings for more than one person are opt-in
    opt = [v.text for v in leaf.values if v.opt_in]
    assert "a group selfie" in opt
    assert not set(V.bank(leaf.id).texts()) & set(opt)
    assert not {s.core for s in V.draw_seeds(random.Random(1), V.list_seeds([(leaf.id, None)], single=True), 90).specs} & set(opt)
    assert opt[0] in V.bank(leaf.id, [opt[0]]).texts()


def test_an_empty_narrowing_drops_the_bank_never_the_slot():
    assert V.bank("camera.angle", []) is None
    s = V.list_seeds([("camera.angle", [])], single=True)
    assert s.core is None and s.spread is None and s.ideas == ()
    # and the writer still writes for it
    t = turn_of(slot_of("<selfie camera angle>, phone photo", "list", "camera angle"), s, 5, ask=FakeWriter())
    assert len(t.variants) == 5


def test_a_single_list_gives_each_variant_a_core_each_value_once_before_repeats():
    s = V.list_seeds([("clothing.top", None)], single=True)
    assert s.core is not None and s.ideas == () and len(s.core.values) >= V.N_OTHER
    n = len(s.core.values)
    cores = [x.core for x in V.draw_seeds(random.Random(2), s, n + 3).specs]
    assert len(set(cores[:n])) == n
    msg = V.messages(slot_of("<clothing>, studio photo", "list", "clothing"),
                     V.draw_seeds(random.Random(2), s, 5), s)[1]["content"]
    assert 'core: "' in msg and "The cores are random values" in msg
    # a list with fewer values than the first write asks for is shown whole: cores would repeat,
    # and the writer copies a repeated core (19 camera angles, 9 selfie angles, for 30 variants)
    for lid in ("camera.angle", "camera.selfie"):
        short = V.list_seeds([(lid, None)], single=True)
        assert short.core is None and short.spread is not None and short.spread.list_id == lid
        d = V.draw_seeds(random.Random(2), short, 30)
        assert [b.list_id for b in d.short] == [lid] and not any(x.core for x in d.specs)
        msg = V.messages(slot_of("<camera angle>, studio photo", "list", "camera angle"), d, short)[1]["content"]
        assert "Spread the variants across these" in msg and all(f'"{t}"' in msg for t in short.spread.texts())
    # several lists: ideas
    multi = V.list_seeds([("camera.angle", None), ("camera.lens", None)])
    assert multi.core is None and multi.spread is None and len(multi.ideas) == 2


def test_short_lists_are_shown_whole_long_ones_as_ideas():
    s = V.list_seeds([("person.gender", None), ("person.hairstyle", None)])
    d = V.draw_seeds(random.Random(4), s, 20)
    assert [b.list_id for b in d.short] == ["person.gender"]
    assert d.ideas and all(lid == "person.hairstyle" for _, lid in d.ideas)
    msg = V.messages(slot_of("a <hairdo>, portrait"), d, s)[1]["content"]
    assert '"woman"; "man"' in msg and "Ideas (random" not in msg
    assert "trans" not in msg and "non-binary" not in msg   # opt-in genders are shown only when asked for
    # each variant's own ideas are on its seed line
    lines = msg.split("Seeds, one line per variant:")[1]
    for i, spec in enumerate(d.specs, 1):
        for t, _ in spec.ideas:
            assert re.search(rf'^{i}\. .*ideas: .*"{re.escape(t)}"', lines, re.M)


def _outfits(n: int = 4) -> V.Bank:
    b = V.bank("person.outfit.casual")
    vals = tuple(x for x in b.values if "{" in x[0])[:n]
    assert len(vals) == n
    return V.Bank(b.list_id, b.label, vals)


def test_the_typical_share_is_shown_no_list_and_no_grooming():
    outfits = _outfits()
    seeds = replace(V.person_seeds(), ideas=(outfits, *V.person_seeds().ideas))
    d = V.draw_seeds(random.Random(4), seeds, 12, "farmer")
    typ = [s for s in d.specs if s.typical]
    assert len(typ) == 4 and not d.short   # a short list is dealt out, never shown whole
    assert all(not s.ideas and "styling and grooming" not in s.develop and s.develop[0] == V.typical_text() for s in typ)
    others = [s for s in d.specs if not s.typical]
    assert all(sum(lid == outfits.list_id for _, lid in s.ideas) == 1 for s in others)
    msg = V.messages(slot_of("a <farmer> in rural Vietnam"), d, seeds)[1]["content"]
    assert "Spread the variants across" not in msg
    for i, s in enumerate(d.specs, 1):
        line = next(x for x in msg.split("\n") if x.startswith(f"{i}. "))
        assert ("ideas:" in line) == (not s.typical)


def test_a_short_list_is_still_shown_whole_without_a_typical_share():
    outfits = _outfits()
    d = V.draw_seeds(random.Random(4), V.Seeds(ideas=(outfits,)), 6)
    assert [b.list_id for b in d.short] == [outfits.list_id] and not d.ideas


def test_a_person_whose_dress_is_implied_is_two_thirds_typical():
    from prompt_programs.vocab import vocabulary
    k = vocabulary().kind("person")
    assert k.aspects.typical_share({}) == pytest.approx(1 / 3, abs=1e-3)
    assert k.aspects.typical_share({"dress": "implied"}) == pytest.approx(2 / 3, abs=1e-3)
    for answers, want in (({}, 10), ({"dress": "implied"}, 20), ({"dress": "implied", "clothes": "in a red raincoat"}, 0)):
        seeds = V.kind_seeds(k, answers=answers)
        d = V.draw_seeds(random.Random(1), seeds, 30, "chef")
        assert sum(s.typical for s in d.specs) == want, answers


def test_no_color_placeholder_reaches_a_writer_request_or_a_variant():
    outfits = _outfits()
    for seeds in (V.Seeds(ideas=(outfits,)), V.list_seeds([(outfits.list_id, outfits.texts())]),
                  replace(V.person_seeds(), ideas=(outfits,)), V.list_seeds([("person.outfit.casual", None)])):
        for r in range(5):
            d = V.draw_seeds(random.Random(r), seeds, 12, "person")
            sl = slot_of("a <person> at a cafe", kind="person" if seeds.person else "free")
            req = V.messages(sl, d, seeds)[1]["content"]
            more = V.more_turn(d, 13, seeds, unseeded_start=True)
            assert not re.search(r"\{\w+\}", req + more), req
            assert not any("{" in v for s in d.specs for v in s.seeds().values())


def test_a_whole_camera_part_is_how_the_picture_is_taken_never_a_device():
    seeds = V.list_seeds([("camera.angle", None), ("camera.lens", None)])
    d = V.draw_seeds(random.Random(2), seeds, 6)
    msg = V.messages(slot_of("a street, <camera>", kind="camera", category="camera"), d, seeds)[1]["content"]
    assert "a specific kind of it" not in msg and "how the picture is taken" in msg


def test_pins_restrict_descent_within_what_the_words_allow():
    pins = V.Pins(regions=("East Asia",))
    east = set(pins.descents())
    assert "Korean" in east and "Nigerian" not in east
    s = V.person_seeds().pinned(pins)
    assert set(s.descent.texts()) == east
    s = V.person_seeds().pinned(V.Pins(descent=("Korean",), gender=("trans man",)))
    assert s.descent.texts() == ["Korean"] and s.gender.texts() == ["trans man"]
    # a picked gender the words don't allow still holds (the user chose it)
    assert V.person_seeds(gender=["woman", "trans woman"]).pinned(V.Pins(gender=("man",))).gender.texts() == ["man"]
    # the words say African; a pick outside them still holds (the user chose it)
    words = V.person_seeds(descent=["Nigerian", "Ghanaian"], stated_descent=True)
    assert words.pinned(V.Pins(descent=("Ghanaian",))).descent.texts() == ["Ghanaian"]
    assert words.pinned(V.Pins(descent=("Korean",))).descent.texts() == ["Korean"]


# --------------------------------------------------------------------------- the writer

PROMPT = "# phone photo, her own living room\n<dominant young woman> standing in her living room in <clothing slightly open in the front>, lit by <lighting>"


def test_the_writer_sees_the_whole_prompt_marked_with_its_notes_and_reasoning_off_json():
    fake = FakeWriter()
    sl = slot_of(PROMPT, "list", "clothing", n=2)
    t = turn_of(sl, V.Seeds(), 10, ask=fake)
    req = fake.calls[0]
    assert "⟦clothing slightly open in the front⟧" in req["user"] and "# phone photo" in req["user"]
    assert "<dominant young woman>" in req["user"]
    assert 'Category word: "clothing"' in req["user"] and req["chunks"] == ["slightly open in the front"]
    assert "one JSON object per line" in req["system"] and req["max_tokens"] == V.turn_tokens(10)
    assert V.FIRST_NOTE in req["user"]
    assert len(t.variants) == 10 and not t.error and not t.streamed


def test_a_person_gets_40_and_its_descent_checked(tmp_path):
    fake = FakeWriter()
    sl = slot_of(PROMPT, "person")
    adults = [v.text for v in vocabulary().get(V.AGE).values if not v.opt_in]   # words that leave age open
    w = written(tmp_path, sl, V.person_seeds(ages=adults), fake)
    assert [c["n"] for c in fake.calls] == [V.TURN] * (V.N_PERSON // V.TURN)   # one session, turns of 10
    assert [c["a"] for c in fake.calls] == [1, 11, 21, 31] and [c["more"] for c in fake.calls] == [False] + [True] * 3
    vs = w.store.variants("a" * 32)
    assert len(vs) == 40
    assert all(V.has_run(v["text"], v["seeds"]["descent"]) and V.has_run(v["text"], "dominant young woman") for v in vs)
    assert all(v["seeds"].get("gender") and v["seeds"]["age"] in adults for v in vs)
    # words that state an age ("young") carry it: no age seed beside them
    assert V.person_seeds(ages=[f"{a}-year-old" for a in range(18, 30)]).age is None


def test_a_slip_degrades_never_raises():
    sl = slot_of(PROMPT, "list", "lighting", n=3)
    for slip in ("raise", "prose", "empty"):
        t = turn_of(sl, V.Seeds(), 10, ask=FakeWriter([slip]))
        assert t.variants == [] and t.error and not t.passed
    # what a variant says is the writer's call: words it reworded or left out drop nothing
    person = turn_of(slot_of(PROMPT, "person"), V.person_seeds(), 10, ask=FakeWriter(["drop_words"]))
    assert len(person.variants) == 10 and not person.dropped


def test_duplicates_and_what_the_pool_has_are_dropped():
    class Same(FakeWriter):
        async def __call__(self, messages, project_id, max_tokens, temperature=0.8):
            req = parse_request(messages)
            return reply_lines([{"n": i, "text": "warm lamplight"} for i in range(1, req["n"] + 1)])
    sl = slot_of(PROMPT, "list", "lighting", n=3)
    t = turn_of(sl, V.Seeds(), 5, ask=Same())
    assert t.texts() == ["warm lamplight"] and t.dropped["duplicate"] == 4
    t = turn_of(sl, V.Seeds(), 3, ask=Same(), have=["Warm lamplight"])
    assert t.variants == [] and t.dropped["duplicate"] == 3


# --------------------------------------------------------------------------- pools: keys and the store

def test_pool_key_is_the_slots_words_line_and_notes_only():
    k = P.pool_key("m", "young woman", "a ⟨young woman⟩ in a kitchen", ["# a note"])
    assert k == P.pool_key("m", "young woman", "a ⟨young woman⟩ in a kitchen", ["# a note"])
    assert k != P.pool_key("m", "young woman", "a ⟨young woman⟩ in a garden", ["# a note"])
    assert k != P.pool_key("m", "young woman", "a ⟨young woman⟩ in a kitchen", [])
    assert k != P.pool_key("other", "young woman", "a ⟨young woman⟩ in a kitchen", ["# a note"])
    assert k != P.pool_key("m", "young woman", "a ⟨young woman⟩ in a kitchen", ["# a note"], minor=["9-year-old"])
    assert len(k) == 32


def test_store_appends_dedupes_and_counts(tmp_path):
    s = P.VariantStore(tmp_path)
    key = "a" * 32
    assert s.variants(key) == [] and not s.has(key)
    s.append(key, {"batch": 0, "variants": [{"text": "warm lamplight", "seeds": {"core": "lamp"}}, {"text": "neon"}]})
    s.append(key, {"batch": 1, "variants": [{"text": "Warm  lamplight"}, {"text": "candles"}]})
    assert [v["text"] for v in s.variants(key)] == ["warm lamplight", "neon", "candles"]
    assert s.variants(key)[0]["seeds"] == {"core": "lamp"}
    s.mark_used(key, ["Warm lamplight", "neon"])
    assert s.mark_used(key, ["warm lamplight"]) == {"warm lamplight": 2, "neon": 1}
    with pytest.raises(ValueError):
        s.append("../escape", {})


ADULTS = [v.text for v in vocabulary().get(V.AGE).values if not v.opt_in]   # "chef": every adult age
YOUNG_AGES = [f"{a}-year-old" for a in range(18, 30)]                       # "young woman"


def test_age_stages_are_what_the_words_and_the_minors_rules_allow():
    assert list(V.age_stages()) == ["young adult", "middle-aged", "older", "elderly"]   # not narrowed yet: adults
    assert list(V.age_stages(ADULTS)) == ["young adult", "middle-aged", "older", "elderly"]
    # 18 and 19 are tagged teen too, but a stage holding an age under 18 needs the minors rules to allow one
    assert "teen" not in V.age_stages(ADULTS) and "18-year-old" in V.age_stages(ADULTS)["young adult"]
    assert V.age_stages(YOUNG_AGES) == {"young adult": YOUNG_AGES}
    teen = ["14-year-old", "15-year-old", "16-year-old"]
    assert V.age_stages(teen) == {"teen": teen}                                   # "a teenage girl"
    # a user list's age under 18 on their line: that age, never the rest of childhood
    got = V.age_stages(ADULTS, ("9-year-old",))
    assert got["child"] == ["9-year-old"] and "baby" not in got and got["teen"] == ["18-year-old", "19-year-old"]
    assert V.stages_of("35-year-old") == ("young adult", "middle-aged") and V.stages_of("nonsense") == ()
    assert (V.age_years("newborn"), V.age_years("34-year-old")) == (0, 34)


def test_a_picked_life_stage_seeds_ages_within_what_the_words_allow():
    chef = V.person_seeds(ages=ADULTS)
    s = chef.pinned(V.Pins(age=("elderly",)))
    assert s.age.texts() == V.age_stages(ADULTS)["elderly"]
    assert {sp.age for sp in V.draw_seeds(random.Random(2), s, 200).specs} <= set(s.age.texts())
    # words that state an age seed none unpinned; a pick seeds within them, so it shows in the variants
    young = V.person_seeds(ages=YOUNG_AGES)
    assert young.age is None
    s = young.pinned(V.Pins(age=("young adult",)))
    assert set(s.age.texts()) == set(YOUNG_AGES)
    d = V.draw_seeds(random.Random(4), s, 40)
    assert all(sp.age in YOUNG_AGES for sp in d.specs) and any("how their age shows" in sp.develop for sp in d.specs)
    # a stage the words rule out, or one under 18 the minors rules don't allow, changes nothing
    assert young.pinned(V.Pins(age=("elderly",))).age is None
    assert chef.pinned(V.Pins(age=("teen", "child", "baby"))).age == chef.age
    # a child the rules allow: only their own ages
    kid = V.person_seeds(ages=["8-year-old", "9-year-old"])
    assert kid.pinned(V.Pins(age=("child",))).age.texts() == ["8-year-old", "9-year-old"]
    # a list slot has no age to pin
    assert V.list_seeds([("person.makeup", None)]).pinned(V.Pins(age=("elderly",))).age is None


def test_picked_years_seed_alongside_stages_within_what_the_person_may_be():
    chef = V.person_seeds(ages=ADULTS)
    pins = V.Pins(age=("elderly",), years=(24, 31))
    assert pins.ages(ADULTS) == ["24-year-old", "31-year-old", *V.age_stages(ADULTS)["elderly"]]
    assert set(chef.pinned(pins).age.texts()) == set(pins.ages(ADULTS))
    # years alone, where the words state an age: only those years the narrowing kept
    young = V.person_seeds(ages=YOUNG_AGES)
    assert young.pinned(V.Pins(years=(24, 50))).age.texts() == ["24-year-old"]
    assert young.pinned(V.Pins(years=(50,))).age is None
    # a year under 18 only where the minors rules allow it
    assert chef.pinned(V.Pins(years=(15,))).age == chef.age
    kid = V.person_seeds(ages=["8-year-old", "9-year-old"])
    assert kid.pinned(V.Pins(years=(9, 12))).age.texts() == ["9-year-old"]
    assert V.year_ages([0, 24]) == ["newborn", "24-year-old"]


# --------------------------------------------------------------------------- drawing

POOL = [{"text": f"variant {i}", "seeds": {"descent": d, "gender": g}}
        for i, (d, g) in enumerate([("Korean", "woman"), ("Nigerian", "man"), ("Polish", "woman"),
                                    ("Japanese", "non-binary person"), ("Peruvian", "man")])]


def test_least_used_draws_use_the_pool_before_repeating():
    uses: Dict[str, int] = {}
    rng = random.Random(1)
    got = []
    drawn = [v for v in POOL if v["seeds"]["gender"] != "non-binary person"]   # opt-in: drawn only when picked
    for _ in range(8):
        p = P.pick(POOL, uses, P.Choice(), rng, "young woman")
        uses[p.text.lower()] = uses.get(p.text.lower(), 0) + 1
        got.append(p.text)
    assert len(set(got[:4])) == 4 and Counter(got) == Counter({v["text"]: 2 for v in drawn})
    # the same seed and counts draw the same
    assert P.pick(POOL, {}, P.Choice(), random.Random(9), "w").text == P.pick(POOL, {}, P.Choice(), random.Random(9), "w").text


def test_a_slot_with_no_pool_goes_in_as_its_own_words_never_dropped():
    for pool in ([], None):
        p = P.pick(pool or [], {}, P.Choice(), random.Random(), "cozy room")
        assert p.text == "cozy room" and p.source == "words" and not p.counted


def test_choices_off_as_written_fixed_and_pinned():
    rng = random.Random()
    assert P.pick(POOL, {}, P.Choice(off=True), rng, "w").text is None
    assert P.pick(POOL, {}, P.Choice(as_written=True), rng, "w").text == "w"
    assert P.pick(POOL, {}, P.Choice(), rng, "w", fixed="kept text").text == "kept text"
    p = P.pick(POOL, {}, P.Choice(values=("variant 3",)), rng, "w")
    assert (p.text, p.source, p.seeds["descent"]) == ("variant 3", "pinned", "Japanese")
    # a pinned text the pool no longer has still holds (Keep from this after a rewrite)
    assert P.pick(POOL, {}, P.Choice(values=("an old draw",)), rng, "w").text == "an old draw"
    # several pinned: least-used among them
    uses = {"variant 1": 3}
    assert P.pick(POOL, uses, P.Choice(values=("variant 1", "variant 2")), rng, "w").text == "variant 2"


def test_the_users_own_variants_draw_with_the_pool():
    c = P.Choice(add=("my own take",))
    uses = {v["text"]: 1 for v in POOL}
    p = P.pick(POOL, uses, c, random.Random(), "w")
    assert (p.text, p.source) == ("my own take", "own")


def test_picked_seeds_filter_the_pool():
    rng = random.Random(2)
    c = P.Choice(pins=V.Pins(regions=("East Asia",)))
    assert {P.pick(POOL, {}, c, rng, "w").seeds["descent"] for _ in range(30)} == {"Korean"}   # the Japanese one is non-binary: opt-in
    c = P.Choice(pins=V.Pins(regions=("East Asia",), gender=("non-binary person",)))
    assert {P.pick(POOL, {}, c, rng, "w").seeds["descent"] for _ in range(30)} == {"Japanese"}
    c = P.Choice(pins=V.Pins(gender=("man",)))
    assert {P.pick(POOL, {}, c, rng, "w").text for _ in range(30)} == {"variant 1", "variant 4"}
    # nothing matching yet: the words, with a single picked descent before them
    p = P.pick(POOL, {}, P.Choice(pins=V.Pins(descent=("Welsh",))), rng, "young woman")
    assert (p.text, p.source) == ("Welsh young woman", "words")
    assert P.pick(POOL, {}, P.Choice(pins=V.Pins(regions=("Oceania",))), rng, "young woman").text == "young woman"


def test_a_picked_life_stage_filters_the_pool_by_each_variants_recorded_age():
    pool = [{"text": "a", "seeds": {"age": "24-year-old"}}, {"text": "b", "seeds": {"age": "37-year-old"}},
            {"text": "c", "seeds": {"age": "72-year-old"}}, {"text": "d", "seeds": {"descent": "Korean"}}]
    rng = random.Random(3)
    c = P.Choice(pins=V.Pins(age=("middle-aged",)))
    assert {P.pick(pool, {}, c, rng, "w").text for _ in range(20)} == {"b"}
    c = P.Choice(pins=V.Pins(age=("young adult", "elderly")))
    assert {P.pick(pool, {}, c, rng, "w").text for _ in range(30)} == {"a", "b", "c"}
    # nothing recorded in that stage yet: the words, and a top-up is due
    c = P.Choice(pins=V.Pins(age=("older",)))
    assert P.pick(pool, {}, c, rng, "w").text == "w" and P.due(pool, {}, c)
    assert P.in_pool(pool, "age") == {"18-24": 1, "35-39": 1, "70-79": 1}
    # any of the picked stages or years
    c = P.Choice(pins=V.Pins(age=("elderly",), years=(24,)))
    assert {P.pick(pool, {}, c, rng, "w").text for _ in range(30)} == {"a", "c"}
    assert {P.pick(pool, {}, P.Choice(pins=V.Pins(years=(37,))), rng, "w").text for _ in range(10)} == {"b"}
    assert P.in_pool_years(pool) == {"24": 1, "37": 1, "72": 1}


def test_choice_wire_form():
    c = P.Choice.of({"values": ["a"], "seeds": {"descent": {"values": ["Korean"], "groups": {"region": ["Europe"]}},
                                                 "gender": {"values": ["trans woman"]}}, "add": ["x"]}, add=["y"])
    assert c.values == ("a",) and c.add == ("x", "y")
    assert c.pins == V.Pins(descent=("Korean",), regions=("Europe",), gender=("trans woman",))
    assert c.to_dict()["seeds"]["gender"] == {"values": ["trans woman"]}
    assert c.to_dict()["seeds"]["descent"] == {"values": ["Korean"], "groups": {"region": ["Europe"]}}
    c = P.Choice.of({"seeds": {"age": {"values": ["young adult", "elderly"]}, "gender": {"values": ["man"]}}})
    assert c.pins == V.Pins(gender=("man",), age=("young adult", "elderly"))
    assert c.to_dict() == {"seeds": {"gender": {"values": ["man"]}, "age": {"values": ["young adult", "elderly"]}}}
    assert c.pins.to_dict() == {"gender": ["man"], "age": ["young adult", "elderly"]}
    c = P.Choice.of({"seeds": {"age": {"values": ["middle-aged"], "years": [24, "31", "x", True, 24]}}})
    assert c.pins == V.Pins(age=("middle-aged",), years=(24, 31))
    assert c.to_dict() == {"seeds": {"age": {"values": ["middle-aged"], "years": [24, 31]}}}
    assert P.Choice.of({"seeds": {"age": {"years": [40]}}}).pins.to_dict() == {"age_years": [40]}
    assert P.Choice.of({"off": True}).to_dict() == {"off": True}
    assert P.Choice.of({"as_written": True}).as_written
    assert P.Choice.of({}).to_dict() is None and P.Choice.of({"any": True}).to_dict() is None
    assert P.Choice.of("junk") == P.Choice()


def test_a_top_up_is_due_at_80_percent_of_a_round():
    pool = [{"text": f"v{i}", "seeds": {}} for i in range(10)]
    assert not P.due(pool, {f"v{i}": 1 for i in range(7)}, P.Choice())
    assert P.due(pool, {f"v{i}": 1 for i in range(8)}, P.Choice())
    assert not P.due(pool, {f"v{i}": 1 for i in range(10)}, P.Choice())          # a new round begins
    assert P.due(pool, {**{f"v{i}": 2 for i in range(8)}, "v8": 1, "v9": 1}, P.Choice())
    assert not P.due(pool, {f"v{i}": 1 for i in range(9)}, P.Choice(values=("v1",)))
    assert P.due(POOL, {}, P.Choice(pins=V.Pins(descent=("Welsh",))))            # picked seeds match nothing yet
    assert P.due(POOL, {}, P.Choice(pins=V.Pins(descent=("Korean",))))           # one match: it would repeat
    many = [{"text": f"k{i}", "seeds": {"descent": "Korean"}} for i in range(P.MIN_MATCH)]
    assert not P.due(many, {}, P.Choice(pins=V.Pins(descent=("Korean",))))     # enough to vary
    big = [{"text": f"v{i}", "seeds": {}} for i in range(P.MAX_POOL)]
    assert not P.due(big, {f"v{i}": 1 for i in range(P.MAX_POOL - 1)}, P.Choice())


def test_unpinned_draws_leave_out_variants_written_for_an_opt_in_gender():
    # a trans woman pinned for <chef>, then unpinned: her variants stay in the pool, drawn only when picked
    pool = [{"text": "chef a", "seeds": {"gender": "woman"}}, {"text": "chef b", "seeds": {"gender": "man"}},
            {"text": "chef c", "seeds": {"gender": "trans woman"}}, {"text": "kid", "seeds": {"gender": "non-binary child"}}]
    assert [v["text"] for v in P.drawable(pool, P.Choice())] == ["chef a", "chef b"]
    assert [v["text"] for v in P.drawable(pool, P.Choice(pins=V.Pins(gender=("trans woman",))))] == ["chef c"]
    # nor beside another pick: Korean and trans woman pinned, then gender cleared
    korean = [{**v, "seeds": {**v["seeds"], "descent": "Korean"}} for v in pool]
    assert [v["text"] for v in P.drawable(korean, P.Choice(pins=V.Pins(descent=("Korean",))))] == ["chef a", "chef b"]
    rng = random.Random(1)
    assert {P.pick(pool, {}, P.Choice(), rng, "chef").text for _ in range(50)} == {"chef a", "chef b"}
    # a pool the words asked for ("a trans woman") draws as before
    asked = [{"text": f"tw {i}", "seeds": {"gender": "trans woman"}} for i in range(3)] + [{"text": "x", "seeds": {}}]
    assert len(P.drawable(asked, P.Choice())) == 4


def test_a_pick_of_several_genders_draws_each_opt_in_ones_too():
    s = V.person_seeds(gender=["woman", "man"]).pinned(V.Pins(gender=("woman", "non-binary person")))
    assert set(s.gender.texts()) == {"woman", "non-binary person"}
    got = Counter(x.gender for x in V.draw_seeds(random.Random(3), s, 200).specs)
    assert set(got) == {"woman", "non-binary person"}


def test_person_pickers():
    got = P.person_pickers(POOL, P.Choice(pins=V.Pins(regions=("East Asia",))), fits=["Korean", "Japanese"])
    d = got["descent"]
    assert d["browse"] == "region" and d["parts"][0]["id"] == "East Asia" and "Korean" in d["parts"][0]["values"]
    assert sum(len(p["values"]) for p in d["parts"]) == len(vocabulary().get("person.ethnicity").values)
    assert d["fits"] == ["Korean", "Japanese"] and d["picked"]["groups"]["region"] == ["East Asia"]
    assert d["in_pool"]["Korean"] == 1
    g = got["gender"]
    assert g["label"] == "Gender" and g["options"] == ["woman", "man", "trans woman", "trans man", "non-binary person"]
    assert g["in_pool"] == {"woman": 2, "man": 2, "non-binary person": 1} and g["fits"] == g["options"]
    assert P.person_pickers(POOL, P.Choice(), gender_fits=["woman", "trans woman"])["gender"]["fits"] == ["woman", "trans woman"]
    # opt-in genders are never drawn unasked but always pickable: every one where the words leave
    # gender open, those of its presentation where they say it
    assert P.person_pickers(POOL, P.Choice(), gender_fits=["woman", "man"])["gender"]["fits"] == g["options"]
    assert P.person_pickers(POOL, P.Choice(), gender_fits=["woman"])["gender"]["fits"] == ["woman", "trans woman"]
    assert P.person_pickers(POOL, P.Choice(), gender_fits=["man"])["gender"]["fits"] == ["man", "trans man"]
    assert P.person_pickers(POOL, P.Choice(), gender_fits=["trans woman"])["gender"]["fits"] == ["trans woman"]
    a = got["age"]
    assert a["label"] == "Age" and a["browse"] == "age_band"
    assert a["options"] == a["fits"] == ["18-24", "25-29", "30-34", "35-39", "40-49", "50-59", "60-69", "70-79", "80+"]   # an adult: no child or teen
    assert a["stages"][0] == {"id": "18-24", "label": "18–24", "span": [18, 24],
                              "years": list(range(18, 25))}
    assert a["stages"][-1]["span"] == [80, 110] and a["stages"][-1]["label"] == "80+"
    assert a["picked"] == {"values": [], "years": []} and a["in_pool_years"] == {}
    from prompt_programs.age_bands import bands
    young = P.person_pickers(POOL, P.Choice(pins=V.Pins(age=("young adult",))), ages=bands(YOUNG_AGES))["age"]
    assert young["options"] == ["18-24", "25-29"] and young["stages"][0]["span"] == [18, 24]
    assert young["legacy_stages"]["young adult"] == list(range(18, 30))
    assert young["picked"] == {"values": ["young adult"], "years": []} and young["in_pool"] == {}


# --------------------------------------------------------------------------- writing in the background

def job_for(sl: V.Slot, seeds: V.Seeds, key: str = "b" * 32, **kw) -> P.Job:
    return P.Job(key=key, slot=sl, seeds=seeds, model="fake", **kw)


def test_the_first_pool_is_written_in_the_background_and_stored(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        job = job_for(slot_of(PROMPT, "person"), V.person_seeds())
        assert w.state(job.key) == "writing"
        assert w.submit(job) and not w.submit(job_for(job.slot, job.seeds))   # one write per pool
        assert w.busy(job.key)
        await w.drain()
        assert w.state(job.key) == "ready" and len(w.store.variants(job.key)) == 40
        rec = tallies(w, job.key)[0]
        assert rec["role"] == "first" and rec["keep"] == ["dominant young woman"] and rec["model"] == "fake"
        assert rec["asked"] == V.TURN and rec["kept"] == V.TURN and rec["logged"] and not rec["streamed"]
        assert not w.submit(job_for(job.slot, job.seeds))   # written already
        # the session is stored with the pool: system, first user turn, then a reply and a user turn per turn
        s = V.Session.of(w.store.session(job.key))
        assert [m["role"] for m in s.messages] == ["system", "user"] + ["assistant", "user"] * 3 + ["assistant"]
        assert len(s.texts) == 40 and s.texts == [v["text"] for v in w.store.variants(job.key)]
        return fake
    assert len(run(go()).calls) == V.N_PERSON // V.TURN
def test_a_failed_first_write_is_not_stored_and_asked_again(tmp_path):
    async def go():
        fake = FakeWriter(["raise", "prose"])   # the first turn, and the fresh one it is asked again from
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        job = job_for(slot_of(PROMPT, "person"), V.person_seeds())
        w.submit(job)
        await w.drain()
        assert len(fake.calls) == 2
        assert w.state(job.key) == "as_written" and w.failed(job.key) and not w.store.has(job.key)
        assert w.store.session(job.key) == {}
        assert P.pick(w.store.variants(job.key), {}, P.Choice(), random.Random(), job.slot.words).text == job.slot.words
        assert not w.submit(job_for(job.slot, job.seeds))   # not again at once (a picker polling)
        assert w.submit(job_for(job.slot, job.seeds), retry=True)   # an explicit retry asks again
        await w.drain()
        assert w.state(job.key) == "ready" and w.failed(job.key) is None
    run(go())
def test_jobs_queued_before_a_loop_start_on_attach_and_submit_works_from_a_thread(tmp_path):
    async def go():
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=FakeWriter())
        job = job_for(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds())
        assert w.submit(job) and w.busy(job.key)
        w.attach()
        await w.drain()
        assert w.store.has(job.key)
        other = job_for(slot_of(PROMPT, "list", "clothing", n=2), V.Seeds(), key="c" * 32)
        await asyncio.to_thread(w.submit, other)
        await asyncio.sleep(0.05)
        await w.drain()
        assert w.store.has(other.key)
    run(go())


def test_draws_count_and_top_up_at_80_percent(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        job = job_for(sl, V.Seeds())
        w.submit(job)
        await w.drain()
        assert len(w.store.variants(job.key)) == 20
        rng = random.Random(3)
        queued_at = None
        for t in range(20):
            pool = w.store.variants(job.key)
            p = P.pick(pool, w.store.uses(job.key), P.Choice(), rng, sl.words)
            if w.drew(job_for(sl, V.Seeds()), p, pool) and queued_at is None:
                queued_at = t + 1
        await w.drain()
        assert queued_at == 16   # 80% of 20
        assert len(w.store.variants(job.key)) == 40
        assert kept(w, job.key)[-1]["role"] == "top_up"
        # a top-up is more turns of the same session: it sees everything written
        last = fake.calls[-1]
        assert last["more"] and last["a"] == 31
        logged = "\n".join(m["content"] for m in last["log"] if m["role"] == "assistant")
        assert all(v["text"] in logged for v in w.store.variants(job.key)[:30])
        # the slot's own words count nothing; a held draw (the judge holds what it doesn't reroll) counts
        before = w.store.uses(job.key)
        w.drew(job_for(sl, V.Seeds()), P.Pick(sl.words, "words"))
        assert w.store.uses(job.key) == before
        held = w.store.variants(job.key)[0]["text"]
        w.drew(job_for(sl, V.Seeds()), P.Pick(held, "fixed"))
        assert w.store.uses(job.key)[held.lower()] == before.get(held.lower(), 0) + 1
    run(go())
def test_picked_seeds_with_nothing_matching_write_a_pinned_batch(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake, paused=lambda: True)   # a pinned batch doesn't wait
        w.attach()
        sl = slot_of(PROMPT, "person")
        w.store.append("d" * 32, {"batch": 0, "variants": POOL})
        choice = P.Choice(pins=V.Pins(descent=("Welsh",)))
        p = P.pick(w.store.variants("d" * 32), {}, choice, random.Random(), sl.words)
        assert p.text == "Welsh dominant young woman"
        assert w.drew(job_for(sl, V.person_seeds(), key="d" * 32), p, choice=choice)
        await asyncio.wait_for(w.drain(), 5)
        assert all(t["pinned"] == {"descent": ["Welsh"]} for t in tallies(w, "d" * 32))
        new = [v for b in kept(w, "d" * 32, "top_up") for v in b["variants"]]
        assert len(new) == V.TOPUP and all(v["seeds"]["descent"] == "Welsh" for v in new)
        assert P.pick(w.store.variants("d" * 32), {}, choice, random.Random(), sl.words).source == "variant"
    run(go())
def test_a_background_top_up_gives_way_to_reading(tmp_path):
    async def go():
        reading = {"on": True}
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=FakeWriter(), paused=lambda: reading["on"])
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        w.store.append("e" * 32, {"batch": 0, "variants": [{"text": "lamp"}]})
        w.submit(job_for(sl, V.Seeds(), key="e" * 32, role="top_up"))
        await asyncio.sleep(0.6)
        assert len(w.store.variants("e" * 32)) == 1 and w.busy("e" * 32)
        reading["on"] = False
        await asyncio.wait_for(w.drain(), 5)
        assert len(w.store.variants("e" * 32)) == 21
    run(go())


def test_more_like_these_is_the_same_call_awaited(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        job = job_for(sl, V.Seeds())
        w.submit(job)
        await w.drain()
        new = await w.more(job_for(sl, V.Seeds()))   # 20 more: two more turns of the pool's session
        assert len(new) == 20 and len(w.store.variants(job.key)) == 40
        assert kept(w, job.key)[-1]["role"] == "more"
        assert [(c["a"], c["n"], c["more"]) for c in fake.calls[-2:]] == [(21, 10, True), (31, 10, True)]
        failing = P.PoolWriter(P.VariantStore(tmp_path / "x"), ask=FakeWriter(["raise"] * 4))
        failing.attach()
        assert await failing.more(job_for(sl, V.Seeds())) == []
    run(go())
def test_a_full_pool_stops_topping_up(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        w.store.append("f" * 32, {"batch": 0, "variants": [{"text": f"v{i}"} for i in range(P.MAX_POOL)]})
        assert await w.run(job_for(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), key="f" * 32, role="top_up")) == []
        assert fake.calls == []
    run(go())


def test_an_idea_that_only_repeats_the_core_is_not_recorded():
    class Echo(FakeWriter):
        async def __call__(self, messages, project_id, max_tokens, temperature=0.8):
            req = parse_request(messages)
            out = []
            for i in range(1, req["n"] + 1):
                core = re.search(r'core: "([^"]+)"', req["seeds"][i]).group(1)
                out.append({"n": i, "text": f"{core}, slightly open in the front no{i}", "idea": core})
            return json.dumps({"variants": out})   # the older whole-reply shape still reads
    s = V.list_seeds([("clothing.top", None)], single=True)
    t = turn_of(slot_of("<clothing slightly open in the front>, studio photo", "list", "clothing"), s, 5, ask=Echo())
    assert len(t.variants) == 5 and all("idea" not in v["seeds"] and v["seeds"]["core"] for v in t.variants)
def test_a_pick_nothing_matches_writes_a_pinned_batch_at_once(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake, paused=lambda: True)   # high priority: no waiting
        w.attach()
        sl = slot_of(PROMPT, "person")
        key = "9" * 32
        assert not w.picked(job_for(sl, V.person_seeds(), key=key), P.Choice(pins=V.Pins(descent=("Welsh",))))  # no pool yet
        w.store.append(key, {"batch": 0, "variants": POOL})
        assert not w.picked(job_for(sl, V.person_seeds(), key=key), P.Choice())                                 # nothing picked
        assert w.picked(job_for(sl, V.person_seeds(), key=key), P.Choice(pins=V.Pins(descent=("Korean",))))  # 1 < MIN_MATCH
        await asyncio.wait_for(w.drain(), 5)
        assert len([v for v in w.store.variants(key) if v["seeds"].get("descent") == "Korean"]) >= P.MIN_MATCH
        assert not w.picked(job_for(sl, V.person_seeds(), key=key), P.Choice(pins=V.Pins(descent=("Korean",))))  # enough now
        choice = P.Choice(pins=V.Pins(descent=("Welsh",), gender=("trans woman",)))
        assert w.picked(job_for(sl, V.person_seeds(), key=key), choice)
        await asyncio.wait_for(w.drain(), 5)
        assert tallies(w, key)[-1]["pinned"] == {"descent": ["Welsh"], "gender": ["trans woman"]}
        last = [v for b in kept(w, key, "top_up")[-V.TOPUP:] for v in b["variants"]]
        assert all(v["seeds"]["descent"] == "Welsh" and v["seeds"]["gender"] == "trans woman" for v in last)
    run(go())
def test_a_picked_life_stage_nothing_matches_writes_a_batch_with_it(tmp_path):
    async def go():
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=FakeWriter(), paused=lambda: True)
        w.attach()
        sl = slot_of("a <young woman> on a rooftop", "person")
        key = "8" * 32
        young = V.person_seeds(ages=YOUNG_AGES)          # "young" states her age: no age seeded unpinned
        w.store.append(key, {"batch": 0, "variants": POOL})
        choice = P.Choice(pins=V.Pins(age=("young adult",)))
        assert w.picked(job_for(sl, young, key=key), choice)
        await asyncio.wait_for(w.drain(), 5)
        assert tallies(w, key)[-1]["pinned"] == {"age": ["young adult"]}
        new = [v for b in kept(w, key, "top_up") for v in b["variants"]]
        assert new and all(v["seeds"]["age"] in YOUNG_AGES for v in new)
        assert len(P.drawable(w.store.variants(key), choice)) >= P.MIN_MATCH
        assert not w.picked(job_for(sl, young, key=key), choice)   # enough now
    run(go())
def test_the_writer_is_shown_the_words_around_the_slot():
    sl = slot_of("taking a low quality cell phone <type of selfie>, slim to avg", "list", "type of selfie")
    assert sl.around() == ("taking a low quality cell phone", ", slim to avg")
    assert slot_of("a <couple> on a bench").around() == ("a", "on a bench")
    msg = V.messages(sl, V.draw_seeds(random.Random(1), V.Seeds(), 3), V.Seeds())
    assert 'It stands between "taking a low quality cell phone" and ", slim to avg"' in msg[1]["content"]
    assert "no article or determiner of its own" in msg[0]["content"]
    assert slot_of("<lighting>").around() == ("(start of line)", "(end of line)")


def test_a_top_up_fills_only_the_room_left_and_more_may_pass_the_cap_by_one_batch(tmp_path):
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        w.store.append("a" * 32, {"batch": 0, "variants": [{"text": f"v{i}"} for i in range(P.MAX_POOL - 5)]})
        new = await w.run(job_for(sl, V.Seeds(), key="a" * 32, role="top_up"))
        assert len(new) == 5 and fake.calls[-1]["n"] == 5 and len(w.store.variants("a" * 32)) == P.MAX_POOL
        assert await w.run(job_for(sl, V.Seeds(), key="a" * 32, role="top_up")) == []
        assert len(await w.more(job_for(sl, V.Seeds(), key="a" * 32))) == V.TOPUP
        assert len(w.store.variants("a" * 32)) == P.MAX_POOL + V.TOPUP
    run(go())


def test_a_top_up_rechecks_the_room_when_it_lands(tmp_path):
    """Another lane (a pick's batch) may fill the pool while a top-up is out: the top-up keeps
    only what still fits under MAX_POOL."""
    async def go():
        fake = FakeWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        key = "b" * 32
        w.store.append(key, {"batch": 0, "variants": [{"text": f"v{i}"} for i in range(P.MAX_POOL - 5)]})

        async def ask(messages, project_id, max_tokens, temperature=0.8):
            # The other lane lands its 3 while this call is out.
            w.store.append(key, {"batch": 1, "variants": [{"text": f"other{i}"} for i in range(3)]})
            return await fake(messages, project_id, max_tokens, temperature)
        w.ask = ask
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        new = await w.run(job_for(sl, V.Seeds(), key=key, role="top_up"))
        assert len(new) == 2 and len(w.store.variants(key)) == P.MAX_POOL
    run(go())


def test_a_person_states_its_gender_and_develops_rotated_aspects():
    sl = slot_of("a <young woman> in a kitchen", "person")
    seeds = V.person_seeds(gender=["woman", "trans woman"], clothes_owned=True)
    d = V.draw_seeds(random.Random(2), seeds, 40, sl.words)
    trans = [x for x in d.specs if x.gender == "trans woman"]
    woman = [x for x in d.specs if x.gender == "woman"]
    assert all(x.gender_needs == ("trans",) for x in trans) and all(x.gender_needs == () for x in woman)
    assert all(len(x.develop) == 2 and "what they wear" not in x.develop and "how their age shows" not in x.develop for x in d.specs)
    assert len({x.develop for x in d.specs}) >= 6                     # no one template
    msg = V.messages(sl, d, seeds)[1]["content"]
    assert 'gender: trans woman' not in msg or trans                    # told only where it adds a word
    if woman:
        assert all('gender:' not in ln for ln in msg.splitlines() if ln.startswith(f"{d.specs.index(woman[0]) + 1}. "))
    # how the variant says it is the writer's call: never a drop
    spec = V.Spec(gender="trans woman", gender_needs=("trans",))
    keep = ["young woman"]
    assert V.check("a young trans woman with a cropped bob", "young woman", keep, spec) == ""
    assert V.check("a young woman with a cropped bob", "young woman", keep, spec) == ""


def test_top_ups_build_on_the_list_values_the_pool_has_not_used_first():
    b = V.Bank("x", "X", tuple((f"v{i}", 1.0) for i in range(10)))
    got = V._spread(random.Random(1), b, 6, used=[f"v{i}" for i in range(6)])
    assert set(got) == {"v6", "v7", "v8", "v9"} | set(got[4:]) and set(got[:4]) == {"v6", "v7", "v8", "v9"}


def test_a_persons_look_ideas_fit_their_age():
    young = [f"{a}-year-old" for a in range(18, 30)]
    old = [f"{a}-year-old" for a in range(70, 90)]
    ideas = [("person.hair_color", None), ("person.hair_texture", None)]
    y = {b.list_id: set(b.texts()) for b in V.person_seeds(ages=young, ideas=ideas).ideas}
    o = {b.list_id: set(b.texts()) for b in V.person_seeds(ages=old, ideas=ideas).ideas}
    assert "salt-and-pepper" not in y["person.hair_color"] and "gray" not in y["person.hair_color"]
    assert "thinning" not in y["person.hair_texture"] and "thinning" in o["person.hair_texture"]
    assert "gray" in o["person.hair_color"]


def test_a_and_an_are_set_right_when_a_variant_is_stored():
    class Off(FakeWriter):
        async def __call__(self, messages, project_id, max_tokens, temperature=0.8):
            req = parse_request(messages)
            return reply_lines([{"n": i, "text": f"a off-center selfie no{i}"} for i in range(1, req["n"] + 1)])
    t = turn_of(slot_of("<selfie camera angle>, phone photo", "list", "camera angle"), V.Seeds(), 3, ask=Off())
    assert t.texts() and all(x.startswith("an off-center selfie") for x in t.texts())

# --------------------------------------------------------------------------- a pick's batch, fast

class GatedWriter(FakeWriter):
    """A FakeWriter whose calls each wait for their own gate, to look at a write mid-flight."""

    def __init__(self, slips: Optional[List[str]] = None):
        super().__init__(slips)
        self.gates: List[asyncio.Event] = []

    async def __call__(self, messages, project_id, max_tokens, temperature=0.8) -> str:
        gate = asyncio.Event()
        self.gates.append(gate)
        try:
            reply = await super().__call__(messages, project_id, max_tokens, temperature)
        except RuntimeError:
            await gate.wait()
            raise
        await gate.wait()
        return reply


async def until(cond, seconds: float = 5.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def open_all(fake: GatedWriter, w: P.PoolWriter) -> None:
    """Let every call through, the ones still to come included, until the writer is done."""
    async def keep_opening():
        while True:
            for g in fake.gates:
                g.set()
            await asyncio.sleep(0.005)
    opener = asyncio.ensure_future(keep_opening())
    try:
        await asyncio.wait_for(w.drain(), 5)
    finally:
        opener.cancel()


def test_the_call_gate_caps_calls_and_grants_by_priority():
    async def go():
        gate = P.CallGate(limit=2, extra=1)
        order: List[str] = []
        release = asyncio.Event()

        async def call(name, prio, urgent=False):
            async with gate.slot(prio, urgent):
                order.append(name)
                await release.wait()
        tasks = [asyncio.ensure_future(call(n, p)) for n, p in (("a0", (1, 0)), ("a1", (1, 1)), ("b1", (1, 1)),
                                                                  ("top", (2, 0)), ("b0", (1, 0)))]
        await until(lambda: len(order) == 2)
        assert order == ["a0", "b0"] and gate.running == 2   # arriving together: first chunks first
        tasks.append(asyncio.ensure_future(call("pick", (0, 0), urgent=True)))   # beyond the cap, at once
        await until(lambda: len(order) == 3)
        assert order[-1] == "pick" and gate.running == 3
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert order == ["a0", "b0", "pick", "a1", "b1", "top"]   # later chunks next, top-ups last
        assert gate.running == 0
    run(go())


# --------------------------------------------------------------------------- descent left out where it can't be true

class Skips(FakeWriter):
    """Writes the descent into even-numbered variants only, as a model leaving it out where it
    can't be true would, listing the others under "rejected"."""

    async def __call__(self, messages, project_id, max_tokens, temperature=0.8):
        req = parse_request(messages)
        self.calls.append(req)
        out, rejected = [], []
        for i in range(1, req["n"] + 1):
            d = re.match(r'"([^"]+)"', req["seeds"].get(i, ""))
            g = re.search(r'gender: ([^,]+)', req["seeds"].get(i, ""))
            said = d and i % 2 == 0
            if d and not said:
                rejected.append(d.group(1))
            out.append({"n": i, "text": f"{ADJ[i]} {d.group(1) + ' ' if said else ''}{g.group(1) + ' ' if g else ''}"
                                        f"{' '.join(req['chunks']) or req['words']} no{i}", "idea": ""})
        return json.dumps({"rejected": rejected, "variants": out})


def test_a_variant_may_leave_its_descent_out_and_records_it_unless_rejected():
    sl = slot_of(PROMPT, "person")
    fake = Skips()
    t = turn_of(sl, V.person_seeds(), 10, ask=fake, rng=random.Random(3))
    assert len(t.variants) == 10 and not t.dropped                       # never dropped for leaving it out
    with_d = [v for v in t.variants if "descent" in v["seeds"]]
    assert len(with_d) == 5 and all(V.has_run(v["text"], v["seeds"]["descent"]) for v in with_d)
    assert dict(t.descents) == {"seeded": 10, "written": 5}
    # the writer is told to give the look, write the word where it reads naturally, or reject it
    system = fake.calls[0]["system"]
    assert "give the person that heritage's look" in system and 'list it under "rejected"' in system
    assert "(must appear)" not in fake.calls[0]["user"]


def test_a_picked_descent_is_asked_for_and_one_the_writer_rejects_goes_unrecorded():
    sl = slot_of(PROMPT, "person")
    fake = Skips()
    seeds = V.person_seeds().pinned(V.Pins(descent=("Korean", "Thai")))
    assert seeds.descent_pinned
    t = turn_of(sl, seeds, 10, ask=fake, rng=random.Random(3))
    assert len(t.variants) == 10 and not t.dropped and t.passed     # the writer's call, never a word match
    # a rejection says the value can't be true in this prompt: no variant of the turn keeps it
    rejected = set(t.rejected)
    assert rejected and not any(v["seeds"].get("descent") in rejected for v in t.variants)
    assert all(v["seeds"]["descent"] in ("Korean", "Thai") for v in t.variants if "descent" in v["seeds"])
    assert "(must appear)" in fake.calls[0]["user"]

# --------------------------------------------------------------------------- ideas per variant

def test_each_variant_has_its_own_ideas_no_repeats_in_a_batch_and_chunks_carry_them():
    seeds = V.person_seeds(ideas=[("person.hair_color", None), ("person.build", None), ("person.hairstyle", None)])
    d = V.draw_seeds(random.Random(11), seeds, 20, "dominant young woman")
    assert all(1 <= len(s.ideas) <= 2 for s in d.specs if V.typical_text() not in s.develop)
    assert all(not s.ideas for s in d.specs if V.typical_text() in s.develop)    # what is typical here, no list idea
    texts = [t for t, _ in d.ideas]
    strict_texts = [t for t, lid in d.ideas if lid != "person.hair_color"]
    assert len(strict_texts) == len(set(strict_texts))                     # open/creative lists never repeat in a batch
    assert not any("{" in t for t in texts)                                # palette slots filled
    for part in V.split(d):                                                # each variant keeps its own
        for s in part.specs:
            assert s in d.specs and part.ideas == [x for sp in part.specs for x in sp.ideas]


def test_idea_counts_are_kept_per_batch_and_a_rejected_idea_counts():
    class Uses(FakeWriter):
        async def __call__(self, messages, project_id, max_tokens, temperature=0.8):
            req = parse_request(messages)
            out, rejected = [], []
            for i in range(1, req["n"] + 1):
                ideas = re.findall(r'"([^"]+)"', req["seeds"][i].split("ideas:")[1]) if "ideas:" in req["seeds"][i] else []
                used = ideas[:1]
                rejected += ideas[1:]
                out.append({"n": i, "text": f"{' '.join(req['chunks']) or req['words']} with {used[0] if used else 'a hat'} no{i}",
                            "idea": "; ".join(used)})
            return json.dumps({"rejected": rejected, "variants": out})
    s = V.list_seeds([("person.hairstyle", None), ("person.hair_color", None)])
    b = turn_of(slot_of("a woman with <hair>, portrait"), s, 8, ask=Uses(), rng=random.Random(2))
    offered, used, rejected = b.ideas["offered"], b.ideas["used"], b.ideas["rejected"]
    assert offered >= 8 and used == 8 and rejected == offered - 8


# --------------------------------------------------------------------------- replies as a local model sends them

def _fenced(variants, rejected=()):
    return "```json\n" + json.dumps({"rejected": list(rejected), "variants": variants}, indent=2) + "\n```"


CARS = [{"n": i + 1, "text": t, "idea": "none"} for i, t in enumerate(
    ["a sleek red sports car", "a vintage silver roadster", "a matte black aerodynamic coupe",
     "a bright yellow convertible", "a wide-bodied electric grand tourer"])]


def test_a_reply_that_answers_talks_and_answers_again_is_read_by_its_last_answer():
    # The shape that kept <sports car> at 5 variants: a fenced object, prose arguing with the
    # seeds, then another fenced object. Reading first "{" to last "}" spanned both.
    second = [{**v, "text": v["text"].replace("a ", "a low ", 1)} for v in CARS]
    reply = (_fenced(CARS, ["logging truck", "taxi"]) + "\n\nWait, looking at the prompt instructions again, "
             "the seeds are *not* sports cars. Let's provide 5 variants where I treat {the seeds} as kinds:\n\n"
             + _fenced(second))
    got = V.parse_reply(reply)
    assert [v["text"] for v in got["variants"]] == [v["text"] for v in second] and got["rejected"] == []


def test_a_reply_with_a_fence_per_variant_or_prose_around_it_is_read():
    assert len(V.parse_reply("Here you go:\n" + _fenced(CARS) + "\nHope these help!")["variants"]) == 5
    assert len(V.parse_reply(json.dumps({"variants": CARS}))["variants"]) == 5
    assert V.parse_reply("Sure! Here are some variants you might like.") is None
    assert V.parse_reply('```json\n{"slots": []}\n```') == {"slots": []}


def test_a_reply_cut_at_the_token_budget_keeps_the_variants_before_the_cut():
    full = _fenced(CARS, ["school bus", "tractor"])
    cut = full[:full.index('"text": "a bright yellow')]   # cut inside variant 4
    got = V.parse_reply(cut)
    assert [v["text"] for v in got["variants"]] == [v["text"] for v in CARS[:3]]
    assert got["rejected"] == ["school bus", "tractor"]
    # an answer closed, then talk cut off mid-sentence (finish_reason "length"): the closed answer
    got = V.parse_reply(full + '\nOne last check: "a ⟦sports car⟧ parked in <place>".\nVariant 1: "')
    assert len(got["variants"]) == 5
    assert V.parse_reply('```json\n{\n  "rejected": [],\n  "variants": [\n    {\n      "n": 1,\n      "te') is None


def test_a_cut_reply_is_written_as_the_variants_that_closed():
    sl = slot_of("a <sports car> parked in <place>, low angle, golden hour", "free", "sports car")
    full = _fenced(CARS)

    async def cut(*a, **k):
        return full[:full.index('"text": "a bright yellow')]
    b = turn_of(sl, V.Seeds(), 5, ask=cut)
    assert len(b.variants) == 3 and b.dropped["missing"] == 2 and not b.error
    # streamed in the old shape and cut at the budget: the outer object never closes
    streamer = FakeStreamer()
    streamer.reply = lambda *a: full[:full.index('"text": "a bright yellow')]
    b = turn_of(sl, V.Seeds(), 5, ask=streamer)
    assert b.streamed and len(b.variants) == 3 and b.dropped["missing"] == 2


def test_a_writes_token_budget_follows_the_variants_it_asks_for():
    fake = FakeWriter()
    turn_of(slot_of(PROMPT, "person"), V.person_seeds(), 5, ask=fake)
    assert fake.calls[0]["max_tokens"] == V.turn_tokens(5) < 1500   # a runaway is cut in seconds
    assert V.turn_tokens(V.TURN) < V.turn_tokens(20) < V.turn_tokens(40) and V.turn_tokens(40) >= V.WRITE_TOKENS


# --------------------------------------------------------------------------- a gender the words carry

GRANDMOTHER = "a small apartment on a rainy evening\na <grandmother> with <her pet>, <light>\n# make it look like a 1990s snapshot"


def test_a_gender_needs_only_the_words_that_tell_it_from_the_others_the_words_allow():
    assert V.gender_needs("woman", "grandmother", ["woman", "trans woman"]) == ()
    assert V.gender_needs("trans woman", "grandmother", ["woman", "trans woman"]) == ("trans",)
    assert V.gender_needs("woman", "grandmother", ["woman"]) == ()
    assert V.gender_needs("trans man", "grandfather", ["man", "trans man"]) == ("trans",)
    # words that narrow nothing: every word of it not in the slot's words (today's rule)
    assert V.gender_needs("woman", "chef") == ("woman",)
    assert V.gender_needs("trans woman", "person") == ("trans", "woman")
    assert V.gender_needs("trans woman", "young woman", ["woman", "trans woman"]) == ("trans",)
    assert V.gender_needs("non-binary person", "chef") == ("non", "binary")
    # a pick outside what the words allow still shows
    assert V.gender_needs("man", "grandmother", ["woman", "trans woman"]) == ("man",)


def test_a_grandmother_is_written_with_no_gender_word_and_a_trans_one_says_so():
    # The overnight run: every seed line said gender "woman", the writer wrote "... grandmother ...",
    # and every variant was dropped for "gender missing", so <grandmother> went out as its word.
    sl = slot_of(GRANDMOTHER, "person")
    seeds = V.person_seeds(gender=["woman", "trans woman"])
    drawn = V.draw_seeds(random.Random(2), seeds, 200, sl.words)
    # trans woman is opt-in: beside woman it isn't drawn, so a grandmother is always a woman and needs no word
    assert {s.gender for s in drawn.specs} == {"woman"} and {s.gender_needs for s in drawn.specs} == {()}
    lines = [s.line() for s in drawn.specs]
    assert not any("gender" in ln for ln in lines)
    # a trans grandmother's seed line says so
    pinned = V.Spec(gender="trans woman", gender_needs=V.gender_needs("trans woman", sl.words, ["woman", "trans woman"]))
    assert pinned.gender_needs == ("trans",) and 'gender: trans woman' in pinned.line()
    reply = _fenced([{"n": 1, "text": "a Bangladeshi grandmother wearing a turquoise cotton T-shirt and straight blue jeans", "idea": ""},
                     {"n": 2, "text": "a stocky Peruvian grandmother with ear-length hair and a gentle, weathered expression", "idea": ""},
                     {"n": 3, "text": "a White American grandmother with wavy hair and a kind, smiling face", "idea": ""}])

    async def ask(*a, **k):
        return reply
    woman = V.Drawn([V.Spec(gender="woman", gender_needs=V.gender_needs("woman", sl.words, ["woman"]))] * 3, [])
    b = turn_of(sl, seeds, 3, ask=ask, drawn=woman)
    assert len(b.variants) == 3 and not b.dropped
    # one written for a trans grandmother that never says so is kept: the writer's call, recorded as drawn
    trans = V.Drawn([V.Spec(gender="trans woman", gender_needs=("trans",))] * 3, [])
    t = turn_of(sl, seeds, 3, ask=ask, drawn=trans)
    assert not t.dropped and all(v["seeds"]["gender"] == "trans woman" for v in t.variants)


def test_a_gender_picked_for_a_grandmother_shows_where_it_tells_her_apart():
    seeds = V.person_seeds(gender=["woman", "trans woman"]).pinned(V.Pins(gender=("trans woman",)))
    assert seeds.gender_fits == ("woman", "trans woman")
    specs = V.draw_seeds(random.Random(1), seeds, 20, "grandmother").specs
    assert {s.gender for s in specs} == {"trans woman"} and {s.gender_needs for s in specs} == {("trans",)}
    seeds = V.person_seeds(gender=["woman", "trans woman"]).pinned(V.Pins(gender=("woman",)))
    assert {s.gender_needs for s in V.draw_seeds(random.Random(1), seeds, 20, "grandmother").specs} == {()}
    # a person whose words narrow nothing shows a picked woman
    seeds = V.person_seeds().pinned(V.Pins(gender=("woman",)))
    assert {s.gender_needs for s in V.draw_seeds(random.Random(1), seeds, 20, "chef").specs} == {("woman",)}


# --------------------------------------------------------------------------- a short first write

def test_a_short_first_write_draws_what_it_has_and_is_asked_again_once(tmp_path, monkeypatch):
    # Overnight, <sports car> kept 5 of 30 (unreadable replies, then timeouts), was stored as its
    # first write, and stayed at 5 for every image.
    sl = slot_of("a <sports car> parked in <place>, low angle, golden hour", "free", "sports car")

    async def go():
        fake = FakeWriter(["", "prose", "prose"])   # 10 kept, then a failed turn and a failed fresh one
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        job = job_for(sl, V.Seeds())
        w.submit(job)
        await w.drain()
        assert len(w.store.variants(job.key)) == V.TURN < V.MIN_POOL and w.state(job.key) == "ready"
        assert not w.first_written(job.key) and w.failed(job.key).startswith("thin")
        first = w.store.variants(job.key)[0]["text"]
        assert not w.submit(job_for(sl, V.Seeds()))   # not at once: after RETRY_AFTER
        monkeypatch.setattr(P, "RETRY_AFTER", 0.0)
        assert w.submit(job_for(sl, V.Seeds()))
        await w.drain()
        assert len(w.store.variants(job.key)) == V.N_OTHER and w.first_written(job.key)
        assert first in json.dumps(fake.calls[-1]["log"], ensure_ascii=False)   # its session goes on
        assert not w.submit(job_for(sl, V.Seeds()))   # done
    run(go())


def test_a_first_write_under_the_minimum_asks_more_turns_up_to_a_cap(tmp_path, monkeypatch):
    # Turns that each keep half pass, yet a pool of them can end short: it asks on, a few turns.
    monkeypatch.setattr(P, "MIN_POOL", 20)
    sl = slot_of("a <sports car> parked in <place>, low angle, golden hour", "free", "sports car")
    fake = FakeWriter(["half"] * 100)
    w = written(tmp_path, sl, V.Seeds(), fake)
    assert len(fake.calls) == V.N_OTHER // V.TURN + 2 and len(w.store.variants("a" * 32)) == 20
    assert fake.calls[-1]["more"] and w.first_written("a" * 32)
    monkeypatch.setattr(P, "MIN_POOL", 1000)
    fake = FakeWriter(["half"] * 100)
    w = written(tmp_path / "2", sl, V.Seeds(), fake)
    assert len(fake.calls) == V.N_OTHER // V.TURN + V.MORE_TURNS   # the cap


def test_a_short_first_write_asked_again_and_short_again_is_left_to_top_ups(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "RETRY_AFTER", 0.0)
    sl = slot_of("a <sports car> parked in <place>, low angle, golden hour", "free", "sports car")

    async def go():
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=FakeWriter(["prose"] * 100))
        w.attach()
        job = job_for(sl, V.Seeds())
        w.store.append(job.key, {"batch": 0, "role": "first", "variants": [{"text": "sleek red sports car", "seeds": {}}]})
        assert not w.first_written(job.key) and w.submit(job)
        await w.drain()
        assert w.first_written(job.key) and not w.submit(job_for(sl, V.Seeds()))
        assert len(w.store.variants(job.key)) == 1
    run(go())


def test_a_variant_that_copies_the_line_before_it_with_another_slot_is_cut_back_not_lost():
    # Rerun of the grandmother prompt: the writer copied "a <grandmother> with" before each pet,
    # and the markup cut kept only "a", so every variant failed "words not kept".
    prompt = GRANDMOTHER
    sl = slot_of(prompt, "free", "pet", n=2)
    reply = _fenced([{"n": 1, "text": "a <grandmother> with her tabby cat curled in her lap", "idea": "cat"},
                     {"n": 2, "text": "a <grandmother> with her pet guinea pig, <light>", "idea": "guinea pig"},
                     {"n": 3, "text": "her bright orange koi in a glass bowl", "idea": "koi"}])

    async def ask(*a, **k):
        return reply
    b = turn_of(sl, V.Seeds(), 3, ask=ask)
    assert b.texts() == ["her tabby cat curled in her lap", "her pet guinea pig", "her bright orange koi in a glass bowl"]


def test_a_variant_that_is_an_article_alone_is_dropped():
    # Overnight, <place> stored "a" and porch_dog's light drew "a": "on a porch, a, an overhead shot".
    assert V.check("a", "place", [], V.Spec()) == "fragment"
    assert V.check("her", "her pet", ["her"], V.Spec()) == "fragment"
    assert V.check("a gravel driveway", "place", [], V.Spec()) == ""


def test_a_variant_that_copies_the_words_up_to_the_next_slot_is_cut_back():
    # Rerun: "short White American grandmother with <her pet>" was stored as "... grandmother with",
    # and the filled prompt read "grandmother with with her cat".
    sl = slot_of(GRANDMOTHER, "person")
    left, right = V.context_words(sl.prompt, sl.span)
    for t in ("short White American grandmother with <her pet>, <light>", "short White American grandmother with"):
        if "<" not in t:
            assert V.repair(t, left, right, words=sl.words)[0] == t   # no markup cut: a variant may end on "with"
            continue
        assert V.repair(t, left, right, words=sl.words)[0] == "short White American grandmother"
def norm(t: str) -> str:
    return " ".join(str(t).split()).lower()

def turn_of(sl: V.Slot, seeds: V.Seeds, n: int, *, ask, have=(), rng=None, drawn=None) -> V.Turn:
    """One session opening turn of `n`, checked (what the pool writer runs first)."""
    drawn = drawn or V.draw_seeds(rng or random.Random(), seeds, n, sl.words)
    return run(V.write_turn(sl, drawn, V.first_turn(sl, drawn, seeds, have), ask=ask, seen={norm(h) for h in have}))

def written(tmp_path, sl: V.Slot, seeds: V.Seeds, ask, *, key: str = "a" * 32, role: str = "first",
            pins: V.Pins = V.Pins()) -> P.PoolWriter:
    """A pool written by the pool writer, its session and all."""
    async def go():
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=ask)
        w.attach()
        w.submit(P.Job(key=key, slot=sl, seeds=seeds, role=role, pins=pins, model="fake"), retry=True)
        await w.drain()
        return w
    return run(go())

def test_a_whole_reply_that_times_out_degrades(monkeypatch):
    monkeypatch.setattr(V, "TURN_SECONDS", 0.05)

    async def slow(*a, **k):
        await asyncio.sleep(1)
        return "{}"
    t = turn_of(slot_of(PROMPT, "person"), V.person_seeds(), 5, ask=slow)
    assert t.variants == [] and t.error == "overall deadline"

def test_a_fresh_first_turn_over_a_pool_is_told_what_it_holds():
    fake = FakeWriter()
    sl = slot_of(PROMPT, "list", "lighting", n=3)
    have = [f"lamp {i}" for i in range(100)]
    d = V.draw_seeds(random.Random(), V.Seeds(), 10, sl.words)
    user = V.first_turn(sl, d, V.Seeds(), have[-V.HAVE_SHOWN:])[1]["content"]
    assert "Already written" in user and "- lamp 99" in user and "- lamp 19\n" not in user
    assert fake is not None


def kept(w: P.PoolWriter, key: str, role: Optional[str] = None) -> List[Dict[str, Any]]:
    """The stored variant lines of a pool (one per variant), of one role or all."""
    return [b for b in w.store.batches(key) if b.get("variants") and (role is None or b.get("role") == role)]

def tallies(w: P.PoolWriter, key: str) -> List[Dict[str, Any]]:
    """Each turn's tally line, in order."""
    return [b for b in w.store.batches(key) if "asked" in b]

def test_a_write_splits_into_turns_with_seeds_drawn_once():
    seeds = V.person_seeds(ideas=[("person.hair_color", None), ("person.build", None)])
    whole = V.draw_seeds(random.Random(4), seeds, 20, "dominant young woman")
    parts = V.split(whole)
    assert [len(p.specs) for p in parts] == [V.TURN] * 2
    assert [s for p in parts for s in p.specs] == whole.specs            # the one draw, in order
    assert [i for p in parts for i in p.ideas] == whole.ideas            # every idea once, shared out
    assert all(p.short == whole.short for p in parts)
    assert len({s.develop for s in whole.specs if V.typical_text() not in s.develop}) == 14   # aspects rotate across turns
    assert sum(V.typical_text() in s.develop for s in whole.specs) == 6        # every third: what is typical here
    assert [len(p.specs) for p in V.split(V.draw_seeds(random.Random(1), V.Seeds(), 17))] == [8, 9]
    assert len(V.split(V.draw_seeds(random.Random(1), V.Seeds(), 5))[0].specs) == 5

def test_objects_split_across_pieces_and_lines_parse():
    r = V.ObjectReader()
    text = ('```json\n{"rejected": ["a {weird} idea"]}\n{"n": 1,\n  "text": "warm \\"lamp\\" light",\n  "idea": ""\n}\n'
            '{"n": 2, "text": broken}\n{"n": 3, "text": "cold {blue} glow", "idea": "screen"}\n```')
    got = []
    for ch in text:           # one character at a time, as a stream may deliver it
        got += r.feed(ch)
    assert got == [{"rejected": ["a {weird} idea"]}, {"n": 1, "text": 'warm "lamp" light', "idea": ""},
                   {"n": 3, "text": "cold {blue} glow", "idea": "screen"}]   # the broken object costs only itself
    # through a turn: pretty-printed objects split over pieces land one by one
    class Pretty(FakeStreamer):
        def reply(self, messages, max_tokens, temperature):
            return "\n".join(json.dumps(json.loads(ln), indent=2) for ln in super().reply(messages, max_tokens, temperature).splitlines())
    fake = Pretty(size=3)
    t = turn_of(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), 10, ask=fake)
    assert len(t.variants) == 10 and t.streamed and fake.whole == 0 and not t.error

def test_the_first_variant_is_stored_before_the_turn_ends(tmp_path):
    async def go():
        fake = FakeStreamer(size=20, delay=0.03)
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        job = job_for(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds())
        w.submit(job)
        await until(lambda: w.store.has(job.key))
        assert len(w.store.variants(job.key)) < V.TURN and not tallies(w, job.key)   # mid-turn
        assert w.state(job.key) == "ready" and w.busy(job.key)
        await w.drain()
        assert len(w.store.variants(job.key)) == V.N_OTHER
        assert all(t["streamed"] and t["first"] is not None for t in tallies(w, job.key))
    run(go())

def test_events_go_out_as_each_variant_lands(tmp_path, monkeypatch):
    seen: List[str] = []
    monkeypatch.setattr("prompt_programs.events.pool_changed", lambda key: seen.append(key))
    t = written(tmp_path, slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), FakeStreamer(size=50))
    assert seen.count("a" * 32) >= V.N_OTHER   # one per variant stored (events.py gathers them per prompt)
    assert t.store.has("a" * 32)

class FirstBad(FakeStreamer):
    """Its first `bad` turns copy a mistake (markup left in every variant), as a session's first slip."""

    def __init__(self, bad: int = 1, **kw: Any):
        super().__init__(**kw)
        self.bad = bad

    def reply(self, messages, max_tokens, temperature):
        text = super().reply(messages, max_tokens, temperature)
        if len(self.calls) <= self.bad:
            text = text.replace("dominant young woman", "dominant young woman {Maori}")
        return text

def test_a_bad_first_turn_is_not_logged_and_the_session_starts_again_once(tmp_path):
    fake = FirstBad(bad=1)
    w = written(tmp_path, slot_of(PROMPT, "person"), V.person_seeds(), fake)
    key = "a" * 32
    assert len(w.store.variants(key)) == V.N_PERSON and len(fake.calls) == V.N_PERSON // V.TURN + 1
    t = tallies(w, key)
    assert not t[0]["logged"] and t[0]["dropped"] == {"markup in text": 10} and not t[0]["restarted"]
    assert all(x["logged"] and x["restarted"] for x in t[1:])
    # asked again from a fresh first turn with fresh seeds, and the failed reply is in no log
    assert not fake.calls[1]["more"] and fake.calls[1]["seeds"] != fake.calls[0]["seeds"]
    s = V.Session.of(w.store.session(key))
    assert "Maori" not in json.dumps(s.messages) and s.restarts == 1
    assert all("Maori" not in json.dumps(c["log"]) for c in fake.calls[1:])
    # a second turn that keeps under half ends the write: the slot stands as written, never an error
    fake = FirstBad(bad=2)
    w = written(tmp_path / "2", slot_of(PROMPT, "person"), V.person_seeds(), fake)
    assert len(fake.calls) == 2 and not w.store.has(key) and w.failed(key) and w.store.session(key) == {}

class Silent(FakeStreamer):
    """Its first `empty` turns come back with no text at all (a refusal or a blank completion)."""

    def __init__(self, empty: int = 99, **kw: Any):
        super().__init__(**kw)
        self.empty = empty

    def reply(self, messages, max_tokens, temperature):
        text = super().reply(messages, max_tokens, temperature)
        return "" if len(self.calls) <= self.empty else text


def test_an_empty_or_refused_reply_is_named_so_not_unreadable():
    t = turn_of(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), 10, ask=Silent())
    assert t.error == V.EMPTY and not t.variants
    t = turn_of(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), 10, ask=Silent(empty=0, size=10**6))
    assert not t.error   # the same turn with its text reads as before

    class Prose(FakeStreamer):
        def reply(self, messages, max_tokens, temperature):
            return "Sure! Here are some ideas."
    t = turn_of(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), 10, ask=Prose())
    assert t.error == "unreadable reply"


def test_an_empty_turn_after_its_restart_stands_as_written_and_is_not_asked_again(tmp_path):
    key = "a" * 32
    fake = Silent()
    w = written(tmp_path, slot_of(PROMPT, "person"), V.person_seeds(), fake)
    assert len(fake.calls) == 2   # the turn, and its one restart
    assert [t["error"] for t in tallies(w, key)] == [V.EMPTY, V.EMPTY]
    assert not w.store.has(key) and w.state(key) == "as_written" and w.failed(key)

    async def again():
        w.attach()
        queued = [w.submit(job_for(slot_of(PROMPT, "person"), V.person_seeds(), key=key, role=role))
                  for role in ("first", "top_up", "early")]
        await w.drain()
        return queued
    assert run(again()) == [False, False, False] and len(fake.calls) == 2   # never asked again by itself

    # More like these is the user asking: it goes ahead, and a pool it writes is a pool again
    fake.empty = 0

    async def more():
        w.attach()
        return await w.more(job_for(slot_of(PROMPT, "person"), V.person_seeds(), key=key))
    assert run(more()) and w.store.has(key) and w.state(key) == "ready"


def test_an_empty_turn_is_asked_again_once(tmp_path):
    fake = Silent(empty=1)
    w = written(tmp_path, slot_of(PROMPT, "person"), V.person_seeds(), fake)
    key = "a" * 32
    assert len(w.store.variants(key)) == V.N_PERSON
    assert tallies(w, key)[0]["error"] == V.EMPTY and all(t["logged"] for t in tallies(w, key)[1:])
    assert w.failed(key) is None


def test_a_later_turn_that_fails_starts_a_fresh_session_told_the_pool(tmp_path):
    class SecondBad(FakeStreamer):
        def reply(self, messages, max_tokens, temperature):
            text = super().reply(messages, max_tokens, temperature)
            return re.sub(r'"text": "[^"]*"', '"text": "lighting"', text) if len(self.calls) == 2 else text

    class Half(FakeStreamer):   # the whole slot is its category word: a cut fragment must not pass
        def reply(self, messages, max_tokens, temperature):
            text = super().reply(messages, max_tokens, temperature)
            return re.sub(r'"text": "[^"]*"', '"text": "a <lighting>"', text) if len(self.calls) == 2 else text
    for fake in (SecondBad(), Half()):
        w = written(tmp_path / type(fake).__name__, slot_of("a kitchen at night, lit by <lighting>", "list", "lighting"),
                    V.Seeds(), fake)
        key = "a" * 32
        t = tallies(w, key)
        assert [x["logged"] for x in t] == [True, False, True]
        assert not fake.calls[2]["more"] and "Already written" in fake.calls[2]["user"]   # fresh, told the pool
        assert len(w.store.variants(key)) == V.N_OTHER
        s = V.Session.of(w.store.session(key))
        assert len(s.texts) == V.TURN and s.restarts == 1   # the fresh session holds only its own turn

def test_only_survivors_are_logged_renumbered(tmp_path):
    class SomeBad(FakeStreamer):
        def reply(self, messages, max_tokens, temperature):
            lines = super().reply(messages, max_tokens, temperature).splitlines()
            return "\n".join(ln.replace("dominant young woman", "dominant young woman {x}") if i % 3 == 0 else ln for i, ln in enumerate(lines))
    fake = SomeBad()
    w = written(tmp_path, slot_of(PROMPT, "person"), V.person_seeds(), fake)
    s = V.Session.of(w.store.session("a" * 32))
    replies = [m["content"] for m in s.messages if m["role"] == "assistant"]
    first = [json.loads(ln) for ln in replies[0].splitlines() if ln.startswith('{"n"')]
    assert len(first) == 6 and [o["n"] for o in first] == list(range(1, 7))   # 4 of 10 dropped
    assert all("{x}" not in o["text"] for r in replies for o in map(json.loads, r.splitlines()) if "text" in o)
    assert fake.calls[1]["a"] == 7   # numbered on from the survivors

def test_a_waited_for_turn_goes_ahead_of_background_turns_in_the_same_session(tmp_path):
    async def go():
        fake = GatedWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        key = "6" * 32
        w.submit(job_for(sl, V.Seeds(), key=key))          # the first write: turn one held
        await until(lambda: len(fake.gates) == 1)
        more = asyncio.ensure_future(w.more(job_for(sl, V.Seeds(), key=key)))
        await asyncio.sleep(0.05)
        assert len(fake.gates) == 1                        # one stream per pool at a time
        await open_all(fake, w)
        assert len(await more) == V.TOPUP
        roles = [b["role"] for b in tallies(w, key)]
        assert roles == ["first", "more", "more", "first"]
        # every turn continued the one log: none opened a second conversation
        assert [c["more"] for c in fake.calls] == [False, True, True, True]
        assert [c["a"] for c in fake.calls] == [1, 11, 21, 31]
    run(go())

def test_more_cuts_a_background_top_up_which_then_stops(tmp_path):
    async def go():
        fake = GatedWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        key = "7" * 32
        w.submit(job_for(sl, V.Seeds(), key=key))
        await open_all(fake, w)
        n0 = len(fake.calls)
        w.submit(job_for(sl, V.Seeds(), key=key, role="top_up"))   # its first turn held
        await until(lambda: len(fake.gates) == n0 + 1)
        more = asyncio.ensure_future(w.more(job_for(sl, V.Seeds(), key=key)))
        # the held top-up turn is cut at once and More's first turn goes out, the top-up's gate still shut
        await until(lambda: len(fake.gates) == n0 + 2)
        assert not fake.gates[n0].is_set()
        await open_all(fake, w)
        assert len(await more) == V.TOPUP
        tl = tallies(w, key)[2:]
        assert [b["role"] for b in tl] == ["top_up", "more", "more"]
        assert tl[0]["error"] == V.CUT and tl[0]["kept"] == 0 and not tl[0]["logged"]
        # the cut turn never joined the log: More's turns number on from the first write
        assert [c["a"] for c in fake.calls[n0:]] == [21, 21, 31]
        assert len(w.store.variants(key)) == V.N_OTHER + V.TOPUP
    run(go())


def test_more_keeps_what_a_cut_top_up_streamed_and_starts_at_once(tmp_path):
    async def go():
        fake = FakeStreamer(size=40, delay=0.05)
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        key = "8" * 32
        fake.delay = 0
        w.submit(job_for(sl, V.Seeds(), key=key))
        await w.drain()
        have = len(w.store.variants(key))
        fake.delay = 0.05
        w.submit(job_for(sl, V.Seeds(), key=key, role="top_up"))
        await until(lambda: len(w.store.variants(key)) >= have + 3)   # part of a turn streamed
        t0 = asyncio.get_running_loop().time()
        fake.delay = 0
        got = await w.more(job_for(sl, V.Seeds(), key=key))
        assert asyncio.get_running_loop().time() - t0 < 1.0             # not the top-up's whole stream
        assert len(got) == V.TOPUP
        cut = [b for b in tallies(w, key) if b["role"] == "top_up"]
        assert len(cut) == 1 and cut[0]["error"] == V.CUT and 3 <= cut[0]["kept"] < V.TURN
        top = [v for b in w.store.batches(key) if b.get("role") == "top_up" for v in b.get("variants") or []]
        assert len(top) == cut[0]["kept"]                               # what closed is kept
        await w.drain()
        assert [b["role"] for b in tallies(w, key)][-3:] == ["top_up", "more", "more"]   # the top-up asks no more
    run(go())


def test_slots_stream_side_by_side_each_first_turn_first(tmp_path):
    async def go():
        fake = GatedWriter()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake, streams=2)
        w.attach()
        keys = ["1" * 32, "2" * 32, "3" * 32]
        for k, n in zip(keys, (1, 2, 3)):
            w.submit(job_for(slot_of(PROMPT, "person" if n == 1 else "list", "" if n == 1 else "clothing", n=n), V.Seeds(), key=k))
        await until(lambda: len(fake.gates) == 2)
        await asyncio.sleep(0.05)
        assert len(fake.gates) == 2                         # the cap on streams
        fake.gates[0].set()
        await until(lambda: len(fake.gates) == 3)
        assert not fake.calls[2]["more"]                    # the third slot's first turn before a later turn
        await open_all(fake, w)
        assert [len(w.store.variants(k)) for k in keys] == [V.N_PERSON, V.N_OTHER, V.N_OTHER]
    run(go())

def test_the_log_is_shortened_past_the_threshold_while_the_pool_stays_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(V, "COMPACT_AT", 25)
    async def go():
        fake = FakeStreamer(size=40)
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        key = "5" * 32
        w.submit(job_for(sl, V.Seeds(), key=key))
        await w.drain()
        gone = w.store.variants(key)[15]["text"]
        w.store.remove(key, [gone])
        await w.more(job_for(sl, V.Seeds(), key=key))
        sent = fake.calls[-1]["log"]
        assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]   # head, then the compact list
        assert sent[3]["content"].startswith("Also already written (most recent last):")
        listed = sent[3]["content"].split("\n\n")[0]
        assert gone not in listed                                                      # never a removed one
        firsts = {json.loads(ln)["text"] for ln in sent[2]["content"].splitlines()}
        assert all(f"- {t}" in listed for t in V.Session.of(w.store.session(key)).texts[:30]
                   if t != gone and t not in firsts)
        s = V.Session.of(w.store.session(key))
        assert len(s.texts) == 40 and len(s.messages) == 2 + 2 * 4 - 1   # the stored log is whole
        assert len(w.store.variants(key)) == 39                          # and so is the pool, less the removed one
    run(go())

def test_a_hung_stream_hits_each_deadline_and_keeps_what_landed(monkeypatch):
    sl = slot_of(PROMPT, "list", "lighting", n=3)
    monkeypatch.setattr(V, "FIRST_TOKEN_SECONDS", 0.1)
    t = turn_of(sl, V.Seeds(), 10, ask=FakeStreamer(first_delay=5))
    assert t.error == "first-token deadline" and not t.variants
    monkeypatch.setattr(V, "STALL_SECONDS", 0.1)
    one = len(json.dumps({"n": 1, "text": "x"}))
    t = turn_of(sl, V.Seeds(), 10, ask=FakeStreamer(size=10, hang=4 * 60))   # sends some, then holds the line open
    assert t.error == "stall deadline" and 0 < len(t.variants) < 10 and one
    monkeypatch.setattr(V, "STALL_SECONDS", 5)
    monkeypatch.setattr(V, "TURN_SECONDS", 0.3)
    t = turn_of(sl, V.Seeds(), 10, ask=FakeStreamer(size=5, delay=0.02))   # a trickle that never stalls
    assert t.error == "overall deadline" and 0 < len(t.variants) < 10
    assert t.seconds < 1

def test_a_stream_that_dies_mid_turn_keeps_what_landed(tmp_path):
    class Dies(FakeStreamer):
        async def stream(self, messages, project_id, max_tokens, temperature=0.8):
            n = 0
            async for piece in super().stream(messages, project_id, max_tokens, temperature):
                n += len(piece)
                if n > 400:
                    raise RuntimeError("connection reset")
                yield piece
    t = turn_of(slot_of(PROMPT, "list", "lighting", n=3), V.Seeds(), 10, ask=Dies(size=20))
    assert t.error.startswith("RuntimeError") and 0 < len(t.variants) < 10

def test_a_provider_that_cannot_stream_takes_the_whole_turn_path():
    from llm_http import StreamUnsupported

    class NoStream(FakeStreamer):
        def stream(self, *a, **k):
            raise StreamUnsupported("anthropic")

    class Refuses(FakeStreamer):
        async def stream(self, *a, **k):
            raise StreamUnsupported("400")
            yield ""
    sl = slot_of(PROMPT, "list", "lighting", n=3)
    for fake in (NoStream(), Refuses()):
        t = turn_of(sl, V.Seeds(), 10, ask=fake)
        assert fake.whole == 1 and len(t.variants) == 10 and not t.streamed and not t.error
    t = turn_of(sl, V.Seeds(), 10, ask=FakeWriter())   # no stream at all
    assert len(t.variants) == 10 and not t.streamed

def test_a_fragment_cut_at_markup_is_dropped():
    prompt = "a woman in a <place>, at dusk"
    sl = slot_of(prompt, "free", "place")
    left, right = V.context_words(prompt, sl.span)
    for reply in ("fighting a <place>", "a <place>, at dusk", "a"):
        text, did = V.repair(reply, left, right, words=sl.words)
        assert V.check(text, sl.words, sl.keep(), V.Spec(), cut="markup" in did) == "fragment"
    text, did = V.repair("a dim alley <thing>", left, right, words=sl.words)
    assert text == "dim alley" and V.check(text, sl.words, sl.keep(), V.Spec(), cut=True) == ""   # its article: the prompt has one
    # grammar words alone are never a variant, cut or not; a phrase may still end on a possessive uncut
    assert V.check("the", "lighting", [], V.Spec()) == "fragment"
    assert V.check("her", "outfit", [], V.Spec()) == "fragment"
    assert V.check("a scarf borrowed from her", "outfit", [], V.Spec()) == ""
    assert V.check("a scarf borrowed from her", "outfit", [], V.Spec(), cut=True) == "fragment"
    # and a cut variant that lost part of the kept words is a fragment of them; uncut, it is the writer's call
    assert V.check("dominant young", "dominant young woman", ["dominant young woman"], V.Spec(), cut=True) == "fragment"
    assert V.check("tall young woman", "dominant young woman", ["dominant young woman"], V.Spec()) == ""

def test_a_session_is_read_back_only_when_whole():
    assert not V.Session.of({}).open and not V.Session.of({"v": 1, "messages": [{"role": "system", "content": "s"}]}).open
    s = V.Session(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "u"}])
    s.log({"role": "user", "content": "x"}, '{"n": 1, "text": "t", "idea": ""}', ["t"])
    back = V.Session.of(json.loads(json.dumps(s.to_dict())))
    assert back.open and back.texts == ["t"] and back.messages == s.messages


def test_a_removed_variant_is_never_stored_again_nor_listed(tmp_path):
    class Repeats(FakeStreamer):   # writes back the first variant it wrote, in every turn
        first = ""

        def reply(self, messages, max_tokens, temperature):
            lines = super().reply(messages, max_tokens, temperature).splitlines()
            if not Repeats.first:
                Repeats.first = json.loads(lines[0])["text"]
            elif len(self.calls) > 3:
                o = json.loads(lines[0])
                o["text"] = Repeats.first
                lines[0] = json.dumps(o)
            return "\n".join(lines)

    async def go():
        fake = Repeats()
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        sl = slot_of(PROMPT, "list", "lighting", n=3)
        key = "4" * 32
        w.submit(job_for(sl, V.Seeds(), key=key))
        await w.drain()
        w.store.remove(key, [Repeats.first])
        await w.more(job_for(sl, V.Seeds(), key=key))
        assert Repeats.first not in [v["text"] for v in w.store.variants(key)]
        assert all(t["dropped"].get("duplicate") == 1 for t in tallies(w, key)[3:])
        # the session is told nothing of the removal (no note about it in the turns)
        assert all("remov" not in c["user"].lower() for c in fake.calls)
    run(go())


def test_vary_on_a_named_thing_keeps_none_of_its_words_and_drops_it_itself():
    import dataclasses
    sl = dataclasses.replace(slot_of("a tourist taking a selfie in front of the <Eiffel Tower>"), kind_of="famous landmark")
    assert sl.keep() == [] and sl.n == V.N_OTHER
    reply = _fenced([{"n": 1, "text": "Statue of Liberty under a hazy summer sky", "idea": ""},
                     {"n": 2, "text": "Eiffel Tower glowing at dusk", "idea": ""},
                     {"n": 3, "text": "Colosseum, its arches warm in the afternoon sun", "idea": ""}])

    async def ask(*a, **k):
        return reply
    t = turn_of(sl, V.Seeds(), 3, ask=ask, drawn=V.Drawn([V.Spec()] * 3, []))
    assert [v["text"] for v in t.variants] == ["Statue of Liberty under a hazy summer sky",
                                               "Colosseum, its arches warm in the afternoon sun"]
    assert t.dropped["names it itself"] == 1
    text = V.messages(sl, V.Drawn([V.Spec()], []), V.Seeds())[-1]["content"]
    assert 'another famous landmark' in text and "Every variant contains exactly" not in text


def test_a_face_is_seeded_as_one_whole_face():
    """A slot bound to the face (vocab "writer": {"pieces"}) gets pieces of three or four parts per
    variant, its core and the rest as ideas, none held back (opt-in) beside the core; in a prompt
    with a child in it those others fit a child's life stage. The writer is told it is one face."""
    import random
    from prompt_programs.vocab import vocabulary
    face = vocabulary().get("person.face")
    assert face.pieces and face.writer_note
    held = {v.text for v in face.values if v.opt_in}
    assert {"slightly narrow nostrils", "fine pores on the cheeks", "a shallow groove above the upper lip"} <= held
    for young in ("", "child"):
        seeds = V.list_seeds([("person.face", None)], single=True, young=young)
        drawn = V.draw_seeds(random.Random(4), seeds, 30, "face")
        for s in drawn.specs:
            pieces = [s.core, *(t for t, _ in s.ideas)]
            assert 3 <= len(pieces) <= 4, pieces
            parts = [face.value(t).tags["piece"][0] for t in pieces]
            assert len(set(parts)) == len(parts), pieces   # one piece per part
            assert not held & {t for t, _ in s.ideas}
            if young:
                assert all("child" in face.value(t).tags.get("life_stage", ["child"]) for t, _ in s.ideas), s.ideas
    prompt = "a boy with <face> and his dog"
    slot = V.Slot(words="face", prompt=prompt, span=(11, 17), kind="list", category="face")
    assert face.writer_note in V.messages(slot, drawn, seeds)[1]["content"]


def test_the_writers_fixed_line_is_kept_and_quoted_back_in_later_turns(tmp_path):
    """Each reply opens with what the prompt fixes ({"fixed"}); the session keeps the first one
    and every later turn quotes it back. The line is never taken for a variant."""
    class Fixed(FakeWriter):
        def reply(self, messages, max_tokens, temperature):
            said = "dusk" if not self.calls else "noon"
            return json.dumps({"fixed": f"{said}, one sports car, low angle"}) + "\n" + \
                super().reply(messages, max_tokens, temperature)

    sl = slot_of("a <sports car> parked in <place>, low angle, golden hour", "free", "sports car")
    assert '{"fixed": "..."}' in V.system_text() and "inside what the prompt fixes" in V.system_text()
    fake = Fixed()
    w = written(tmp_path, sl, V.Seeds(), fake)
    assert len(fake.calls) > 1 and not fake.calls[0]["more"]
    assert all('You said the prompt fixes: "dusk, one sports car, low angle".' in c["user"]
               for c in fake.calls[1:])
    key = "a" * 32
    assert V.Session.of(w.store.session(key)).fixed == "dusk, one sports car, low angle"
    assert not any("fixed" in v["text"] for v in w.store.variants(key))
    assert "You said" not in V.more_turn(V.Drawn([V.Spec()], []), 2, V.Seeds())


# --------------------------------------------------------------------------- kept words on a person's every turn

def test_a_person_slots_kept_words_lead_its_seed_lines_and_every_turn_repeats_them():
    """A role noun ("nurse") beside a seed line's bare gender noun ("man") was dropped for it, and the
    turn copied that shape: every turn, the later ones too, opens each such seed line with the kept
    words and says them again after the seed lines."""
    sl = slot_of("a photo of a <nurse> in a hospital hallway", "person")
    drawn = V.draw_seeds(random.Random(1), V.person_seeds(), 10, sl.words)
    assert any(s.gender_needs for s in drawn.specs)
    reminder = 'Every variant contains these words, exactly and in order: "nurse".'
    lead = re.compile(r'^\d+\. "nurse" who is "', re.M)
    texts = {
        "first": V.first_turn(sl, drawn, V.person_seeds())[1]["content"],
        "more": V.more_turn(drawn, 11, V.person_seeds(), slot=sl),
        "fork first": V.fork_first_turn(sl, drawn, V.person_seeds()),
        "fork more": V.fork_more_turn(sl, drawn, 11, V.person_seeds()),
    }
    for name, text in texts.items():
        assert reminder in text, name
        assert len(lead.findall(text)) == sum(1 for s in drawn.specs if s.gender_needs), name
    # the gender is still on the line, after the kept words
    assert re.search(r'^11\. "nurse" who is "[^"]+"(?: \([^)]*\))?(?: \(must appear\))?, gender: (?:man|woman),', texts["fork more"], re.M)


def test_no_keep_reminder_where_nothing_is_kept_or_no_line_names_who():
    lighting = slot_of(PROMPT, "list", "lighting", n=3)
    drawn = V.draw_seeds(random.Random(1), V.Seeds(), 10, lighting.words)
    assert V.keep_reminder(lighting, drawn) == "" and "who is" not in V.fork_more_turn(lighting, drawn, 11, V.Seeds())
    nurse = slot_of("a photo of a <nurse> in a hospital hallway", "person")
    drawn = V.draw_seeds(random.Random(1), V.person_seeds(), 10, nurse.words)
    for spec in drawn.specs:   # the words say who the person is: no seed line names it
        spec.gender_needs = ()
    assert V.keep_reminder(nurse, drawn) == "" and "who is" not in V.fork_more_turn(nurse, drawn, 11, V.person_seeds())


def test_a_role_noun_with_its_gender_said_in_natural_english_keeps_the_whole_turn():
    """The docs harness on a local Qwen: every seed line of <barista> named a gender ('gender: "man"'),
    the writer wrote "Portuguese male barista ...", and all 40 were dropped for "gender missing", so
    the slot showed Couldn't vary this. How a variant says its gender is the writer's: every variant
    is kept and records the gender it was given, and every turn asks for it in natural English, a
    man as plainly as a woman, never "barista man"."""
    sl = slot_of("A young <barista> laughing behind the counter of a small Lisbon café", "person")
    drawn = V.draw_seeds(random.Random(4), V.person_seeds(), 4, sl.words)
    assert all(s.gender in ("man", "woman") and s.gender_needs for s in drawn.specs)
    adjective = {"man": "male", "woman": "female"}
    lines = [{"n": i + 1, "text": f"Portuguese {adjective[s.gender]} barista in a crisp white shirt and dark apron {i}",
              "idea": ""} for i, s in enumerate(drawn.specs)]
    reply = _fenced(lines)

    async def ask(*a, **k):
        return reply
    b = turn_of(sl, V.person_seeds(), 4, ask=ask, drawn=drawn)
    assert len(b.variants) == 4 and not b.dropped and b.passed
    assert [v["seeds"]["gender"] for v in b.variants] == [s.gender for s in drawn.specs]
    # the seed line gives the gender unquoted, and every turn asks for natural English beside the kept words
    assert all(re.search(r'gender: (?:man|woman)(?:,|$)', s.line()) for s in drawn.specs)
    for text in (V.first_turn(sl, drawn, V.person_seeds())[1]["content"], V.fork_first_turn(sl, drawn, V.person_seeds()),
                 V.more_turn(drawn, 5, V.person_seeds(), slot=sl), V.fork_more_turn(sl, drawn, 5, V.person_seeds())):
        assert "says the whole of the gender its line gives" in text and "never in place of them" in text
        assert '"male"' in text and '"trans man"' in text and '"barista man" or "man barista"' in text
    rule = next(x for x in vocabulary().kind("person").seed_rules if x.startswith("gender:"))
    assert "a man as plainly as a woman" in rule and '"barista man"' in rule
    assert V.retry_note(sl, {"gender missing": 40}) == ""   # no such drop any more: nothing to mend


# --------------------------------------------------------------------------- review round 1

def test_a_cut_top_up_closes_its_fork_stream_in_its_own_task_before_it_returns(tmp_path, monkeypatch):
    """A top-up cut while a delta waits in the buffer closes the slot fork it reads (which holds a
    plan turn) in the task that reads it, before the cut returns: never later, from the collector."""
    from prompt_programs import session as fluent_session
    key = "c" * 32
    closed: List[Any] = []

    async def fake_stream_slot_fork(scope_key, pool_key, text, **kw):
        try:
            for i in range(50):
                if i == 1:
                    w._cuts[key].set()   # More like these takes the pool mid-turn
                yield '{"n": %d, "text": "warm lamp light no%d", "idea": ""}\n' % (i + 1, i)
        finally:
            closed.append(asyncio.current_task())

    monkeypatch.setattr(fluent_session, "stream_slot_fork", fake_stream_slot_fork)
    monkeypatch.setattr(fluent_session, "slot_fork_state", lambda *a, **k: None)
    monkeypatch.setattr(fluent_session, "rollover_slot_fork_if_needed", lambda *a, **k: asyncio.sleep(0, result=False))
    w = P.PoolWriter(P.VariantStore(tmp_path), ask=V.ask_writer)

    async def go():
        w.attach()
        job = P.Job(key=key, slot=slot_of(PROMPT, "list", "lighting", n=3), seeds=V.Seeds(), role="top_up",
                    model="fake", scope_key="tab")
        await w.run(job)
        return list(closed)   # straight after the cut returns, no loop turn in between
    got = run(go())
    assert len(got) == 1, "the fork stream was left open when the cut top-up returned"


def test_one_empty_turn_after_an_earlier_restart_does_not_stand_the_pool_as_written(tmp_path):
    """Standing as written takes an empty turn and its immediate restart empty too: a prose reply
    restarted fine, then one blank turn, ends that write but leaves the pool to later writes."""
    class ProseThenBlank(FakeStreamer):
        def reply(self, messages, max_tokens, temperature):
            text = super().reply(messages, max_tokens, temperature)
            return {1: "Sure! Here are some ideas.", 3: ""}.get(len(self.calls), text)
    key = "a" * 32
    w = written(tmp_path, slot_of(PROMPT, "person"), V.person_seeds(), ProseThenBlank())
    assert [t.get("error") for t in tallies(w, key)] == ["unreadable reply", None, V.EMPTY]
    assert key not in w._as_written
    assert w.submit(job_for(slot_of(PROMPT, "person"), V.person_seeds(), key=key, role="top_up"))


def test_a_top_up_waiting_on_the_pool_asks_nothing_once_it_stands_as_written(tmp_path):
    key = "a" * 32
    fake = Silent(first_delay=0.05)

    async def go():
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake)
        w.attach()
        more = asyncio.ensure_future(w.more(job_for(slot_of(PROMPT, "person"), V.person_seeds(), key=key)))
        await until(lambda: len(fake.calls) >= 1)
        assert w.submit(job_for(slot_of(PROMPT, "person"), V.person_seeds(), key=key, role="top_up"))
        await more
        await w.drain()
        return w
    w = run(go())
    assert key in w._as_written
    assert len(fake.calls) == 2, "the queued top-up asked after the pool stood as written"


def test_a_late_rejected_line_takes_its_seed_off_variants_already_kept(tmp_path):
    """A fork turn writes its "rejected" line last, after the variants were stored as they landed:
    the turn takes the rejected seed off them, and the pool applies it with the stored records."""
    sl = slot_of(PROMPT, "person")
    drawn = V.Drawn([V.Spec(descent="Korean"), V.Spec(descent="Thai")], [])
    reply = "\n".join([json.dumps({"n": 1, "text": "tall Korean dominant young woman", "idea": ""}),
                       json.dumps({"n": 2, "text": "lanky dominant young woman in a blazer", "idea": ""}),
                       json.dumps({"rejected": ["Thai"]})])

    async def ask(*a, **k):
        return reply
    t = turn_of(sl, V.person_seeds(), 2, ask=ask, drawn=drawn)
    assert [v["seeds"].get("descent") for v in t.variants] == ["Korean", None]
    assert t.unseeded == {"lanky dominant young woman in a blazer": ["descent"]}
    assert dict(t.descents) == {"seeded": 2, "written": 1}
    store = P.VariantStore(tmp_path)
    key = "d" * 32
    store.append(key, {"batch": 0, "variants": [{"text": v["text"], "seeds": {"descent": d.descent}}
                                                for v, d in zip(t.variants, drawn.specs)]})
    store.append(key, {"batch": 0, "variants": [], "unseeded": t.unseeded})
    assert [v["seeds"].get("descent") for v in store.variants(key)] == ["Korean", None]
