"""Templates: titles made of ordinary parts that can each be changed, and removed whole."""

import pytest

from productions.runner import ProductionProgramError, run_program, summarize_timeline


def program(body):
    lines = "\n".join("    " + ln for ln in body.strip().splitlines())
    return f"@production(width=1280, height=720, fps=24)\ndef build(p):\n{lines}\n"


async def run(body, edits=None):
    return await run_program(program_source=program(body), slots={}, edits=edits)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


@pytest.mark.parametrize("name, args, parts", [
    ("title", 'title="Night market", subtitle="Fridays"', ["title", "rule", "subtitle"]),
    ("lower_third", 'name="Maya Okafor", role="Head of Design"', ["bar"]),
    ("quote", 'quote="Cook where people watch.", by="Ana"', ["marks", "quote", "by"]),
    ("chapter", 'number=3, title="The kitchens"', ["number", "rule", "title"]),
    ("end", 'title="See you", action="Plan a visit", link="example.com", icon="pin"', ["icon", "title", "action", "link"]),
])
async def test_each_template_is_its_parts(name, args, parts):
    tl = await run(f'a = p.card("a", dur=3)\nparts = p.template("t", "{name}", over=a, {args})\nassert sorted(parts) == {sorted(parts)!r}')
    it = items(tl)
    for part in parts:
        d = it[f"t-{part}"]
        assert d["template"] == {"id": "t", "name": name} and d["part"] == part and d["start"] == 0.0
    assert not tl["warnings"]


async def test_parts_are_changed_like_any_item():
    body = 'a = p.card("a", dur=3)\np.template("t", "title", over=a, title="Night market", background="#102030")'
    tl = await run(body, {"overrides": {"t-title": {"text": "Day market", "look": "neon"}, "t-rule": {"hidden": True}}})
    it = items(tl)
    assert it["t-title"]["text"] == "Day market" and it["t-title"]["look"] == "neon"
    assert "t-rule" not in it and it["t-background"]["element"]["fill"] == "#102030"


async def test_a_template_by_hand_and_bad_ones():
    tl = await run('a = p.card("a", dur=3)', {"added": {"c1": {"kind": "template", "name": "chapter", "over": "a",
                                                                 "params": {"number": 2, "title": "Two"}}}})
    assert items(tl)["c1-number"]["text"] == "02"
    with pytest.raises(ProductionProgramError, match="title, lower_third"):
        await run('a = p.card("a", dur=3)\np.template("t", "poster", over=a)')
    with pytest.raises(ProductionProgramError, match="it takes: title, subtitle"):
        await run('a = p.card("a", dur=3)\np.template("t", "title", over=a, headline="x")')


async def test_a_whole_template_is_removed_and_reported_as_one():
    body = 'a = p.card("a", dur=3)\np.template("q", "quote", over=a, quote="Cook where people watch.", by="Ana")'
    parts = ("q-marks", "q-quote", "q-by")
    tl = await run(body, {"overrides": {i: {"hidden": True} for i in parts}})
    assert not any(i.startswith("q-") for i in items(tl))
    assert {r["id"]: r.get("template") for r in tl["removed"]} == {i: {"id": "q", "name": "quote"} for i in parts}
    assert summarize_timeline(tl)["removed"] == ["q (the whole quote, every part)"]
    # One part taken out is reported as that part.
    one = await run(body, {"overrides": {"q-marks": {"hidden": True}}})
    assert summarize_timeline(one)["removed"] == ["q-marks"]


async def test_parts_can_be_left_out():
    tl = await run('a = p.card("a", dur=3)\nparts = p.template("t", "chapter", over=a, title="Two", without=("rule",))\n'
                   'assert sorted(parts) == ["number", "title"]')
    assert "t-rule" not in items(tl) and "t-number" in items(tl)
    with pytest.raises(ProductionProgramError, match="background, number, rule, title"):
        await run('a = p.card("a", dur=3)\np.template("t", "chapter", over=a, without=["frame"])')
