"""Fluent variety dial and seeding/draw fixes (Parts A, B, and C):
- Part A: per-variant descent/age context weighting, no open-age leak, soft frequency decay on
  natural-prior closed lists vs strict uniqueness on creative lists, room.json tier demotion,
  and N_OTHER = 20.
- Part B: typicality-tagged variants and variety-controlled draw curve reacting continuously to
  0.0..1.0 without rewriting pools.
- Part C: bucketed write keys, temperature/tier/rule interpolation, zero re-reads across buckets,
  and continuous draw-time plumbing through routes and hot-draw signatures."""

from __future__ import annotations

import asyncio
import json
import random
from collections import Counter
from typing import Any, Dict, List

import pytest

from prompt_programs import kinds as K
from prompt_programs import slots as S
from prompt_programs import variant_pools as P
from prompt_programs import variants as V
from prompt_programs import vocab as VB
from routes.generation import _fluent_variety, hot_draw_signature


# --------------------------------------------------------------------------- Part A: seeding & vocab

def _adult_ages() -> List[str]:
    age_leaf = VB.vocabulary().get(V.AGE)
    assert age_leaf is not None
    return [v.text for v in age_leaf.values if v.text.endswith("-year-old") and int(v.text.split("-")[0]) >= 18]


def test_open_age_person_never_leaks_graying_onto_young_specs():
    """Open age must apply age context per spec rather than collapsing all ages onto `look`."""
    seeds = V.person_seeds(ages=_adult_ages(), ideas=[("person.hair_color", None)])
    assert seeds.age is not None, "open adult ages should produce an age draw bank"
    d = V.draw_seeds(random.Random(42), seeds, 120, "woman", variety=0.55)
    gray_words = {"gray", "silver", "white", "salt-and-pepper", "steel gray", "silver-white", "streaked with gray"}
    young_hair = []
    elderly_hair = []
    for sp in d.specs:
        if not sp.age or not sp.ideas:
            continue
        yrs = int(sp.age.split("-")[0])
        hc = [t for t, lid in sp.ideas if lid == "person.hair_color"]
        if yrs <= 28:
            young_hair.extend(hc)
        elif yrs >= 65:
            elderly_hair.extend(hc)
    assert young_hair, "expected hair color ideas on young specs"
    assert not any(t in gray_words for t in young_hair), f"gray leaked onto young specs: {young_hair}"
    assert elderly_hair and any(t in gray_words for t in elderly_hair), f"expected graying on elderly specs: {elderly_hair}"


def test_stated_east_asian_descent_respects_natural_hair_priors_and_soft_decay():
    """Both single stated descent ('Japanese') and regional stated descent ('East Asian') keep
    natural hair priors across 40 specs via soft decay (black/dark brown repeat naturally instead
    of exhausting into blonde/red), while creative lists (hairstyle, outfit) stay strictly unique."""
    young_ages = [f"{y}-year-old" for y in range(20, 30)]

    # 1) Single stated descent -> seeds.descent_context carries the stated descent name even when s.descent is omitted
    single = V.person_seeds(
        descent=["Japanese"],
        stated_descent=True,
        ages=young_ages,
        ideas=[("person.hair_color", None), ("person.hairstyle", None), ("person.outfit.casual", None)],
    )
    assert single.descent_context == ("Japanese",)

    # 2) Regional stated descent -> per-spec s.descent re-weights each spec's ideas
    regional = V.person_seeds(
        descent=["Chinese", "Japanese", "Korean", "Taiwanese"],
        stated_descent=True,
        ages=young_ages,
        ideas=[("person.hair_color", None), ("person.hairstyle", None), ("person.outfit.casual", None)],
    )

    for label, seeds in (("single", single), ("regional", regional)):
        all_hair: List[str] = []
        for seed in (7, 13, 29):
            d = V.draw_seeds(random.Random(seed), seeds, 40, "young East Asian woman", variety=0.55)
            hair_colors = [t for t, lid in d.ideas if lid == "person.hair_color"]
            hairstyles = [t for t, lid in d.ideas if lid == "person.hairstyle"]
            outfits = [t for t, lid in d.ideas if lid == "person.outfit.casual"]
            all_hair.extend(hair_colors)
            # Soft decay allows natural repeats of "black" or "dark brown" within a batch
            assert Counter(hair_colors).most_common(1)[0][1] >= 2, label
            # Creative/open lists keep strict batch-wide uniqueness
            assert len(hairstyles) == len(set(hairstyles)), label
            assert len(outfits) == len(set(outfits)), label

        assert len(all_hair) >= 24, label
        dark_share = sum(1 for c in all_hair if c in ("black", "dark brown")) / len(all_hair)
        assert dark_share >= 0.70, f"{label}: expected >=70% black/dark brown hair, got {dark_share:.1%}: {all_hair}"


def test_variety_scales_context_mismatch_relaxation_for_stated_descent():
    """At 0.0 and 0.55, natural descent priors dominate; at 1.0, mismatch penalties relax so
    non-typical shades appear far more often."""
    young_ages = [f"{y}-year-old" for y in range(20, 30)]
    seeds = V.person_seeds(
        descent=["Chinese", "Japanese", "Korean", "Taiwanese"],
        stated_descent=True,
        ages=young_ages,
        ideas=[("person.hair_color", None)],
    )

    def non_dark_rate(v: float) -> float:
        colors: List[str] = []
        for s in range(6):
            d = V.draw_seeds(random.Random(100 + s), seeds, 40, "young East Asian woman", variety=v)
            colors.extend(t for t, lid in d.ideas if lid == "person.hair_color")
        assert colors
        return sum(1 for c in colors if c not in ("black", "dark brown")) / len(colors)

    r_grounded = non_dark_rate(0.0)
    r_default = non_dark_rate(0.55)
    r_wild = non_dark_rate(1.0)
    assert r_grounded <= 0.12, f"0.0 too noisy: {r_grounded:.2f}"
    assert r_default <= 0.28, f"0.55 too noisy: {r_default:.2f}"
    assert r_wild > r_default + 0.40, f"1.0 should relax priors noticeably ({r_wild:.2f} vs {r_default:.2f})"


def test_room_vocab_demotes_utility_and_transit_rooms_and_n_other_is_20():
    """Utility/clinical/transit rooms must not be tier 'typical'; N_OTHER first write is 20."""
    leaf = VB.vocabulary().get("interior_space.room")
    assert leaf is not None
    by_short = {v.short: v.tier for v in leaf.values if v.short}
    for demoted in ("laundry room", "laundromat", "auto garage", "home garage", "concrete stairwell",
                    "elevator", "parking garage", "waiting room", "exam room", "dental office", "locker room"):
        assert by_short[demoted] == "plausible", f"{demoted!r} should be plausible, got {by_short[demoted]!r}"
    assert any(v.tier == "typical" and "living room" in v.text for v in leaf.values)
    assert any(v.tier == "typical" and "kitchen" in v.text for v in leaf.values)
    assert V.N_OTHER == 20
    assert V.N_PERSON == 40
    assert K.Kind(id="x").first_write == 20
    assert VB.vocabulary().kind("person").first_write == 40


# --------------------------------------------------------------------------- Part B: draw curve

def _mixed_pool() -> List[Dict[str, Any]]:
    """A realistic 20-variant pool mixing turn-0 typical items and later-turn unusual items."""
    out: List[Dict[str, Any]] = []
    for i in range(10):
        out.append({"text": f"typical_{i}", "seeds": {}, "batch": 0, "turn": 0, "typical": True, "score": 1.0})
    for i in range(5):
        out.append({"text": f"plausible_{i}", "seeds": {}, "batch": 1, "turn": 1, "score": 0.55})
    for i in range(5):
        out.append({"text": f"unusual_{i}", "seeds": {}, "batch": 2, "turn": 2, "score": 0.15})
    return out


def test_draw_curve_reacts_continuously_from_grounded_to_wild_without_pool_rewrite():
    """On the exact same pool, 0.0 concentrates on top typical variants, 0.55 opens grounded
    (~70-90%) while rotating cleanly, and 1.0 gives tail/unusual variants full airtime."""
    pool = _mixed_pool()

    def fresh_rates(v: float) -> tuple[float, float]:
        picks = [P.pick(pool, {}, P.Choice(), random.Random(s), "slot", variety=v).text for s in range(400)]
        typ = sum(1 for t in picks if t and t.startswith("typical_")) / len(picks)
        unu = sum(1 for t in picks if t and t.startswith("unusual_")) / len(picks)
        return typ, unu

    typ_0, unu_0 = fresh_rates(0.0)
    typ_55, unu_55 = fresh_rates(0.55)
    typ_1, unu_1 = fresh_rates(1.0)

    assert typ_0 >= 0.97 and unu_0 <= 0.01
    assert 0.65 <= typ_55 <= 0.92 and unu_55 < typ_55
    assert unu_1 > typ_1 * 0.4 and unu_1 > unu_55 + 0.15

    # Sequential draws with use-count tracking:
    # At 0.0, soft rotation concentrates near mode collapse (repeats top typical items).
    uses_0: Dict[str, int] = {}
    seq_0 = []
    rng = random.Random(1)
    for _ in range(20):
        t = P.pick(pool, uses_0, P.Choice(), rng, "slot", variety=0.0).text
        assert t is not None
        seq_0.append(t)
        uses_0[t.lower()] = uses_0.get(t.lower(), 0) + 1
    assert sum(1 for t in seq_0 if t.startswith("typical_")) >= 19
    assert len(set(seq_0)) < 15

    # At 0.55, strict least-used band rotates cleanly with zero repeats in first 20 draws,
    # while front-loading typical items in the first 10 draws.
    uses_55: Dict[str, int] = {}
    seq_55 = []
    rng = random.Random(1)
    for _ in range(20):
        t = P.pick(pool, uses_55, P.Choice(), rng, "slot", variety=0.55).text
        assert t is not None
        seq_55.append(t)
        uses_55[t.lower()] = uses_55.get(t.lower(), 0) + 1
    assert len(set(seq_55)) == 20
    assert sum(1 for t in seq_55[:10] if t.startswith("typical_")) >= 7

    # At 1.0, strict least-used band rotates cleanly with zero repeats in first 20 draws,
    # and front-loads unusual/plausible items ahead of typical ones.
    uses_1: Dict[str, int] = {}
    seq_1 = []
    rng = random.Random(1)
    for _ in range(20):
        t = P.pick(pool, uses_1, P.Choice(), rng, "slot", variety=1.0).text
        assert t is not None
        seq_1.append(t)
        uses_1[t.lower()] = uses_1.get(t.lower(), 0) + 1
    assert len(set(seq_1)) == 20
    assert sum(1 for t in seq_1[:10] if not t.startswith("typical_")) >= 6


def test_own_added_variants_stay_grounded_and_pinned_choices_stay_uniform():
    """User-added variants (Choice.add) must not be buried at the tail; pinned choices stay uniform."""
    pool = _mixed_pool()
    hits = sum(
        1 for s in range(200)
        if P.pick(pool, {}, P.Choice(add=("my custom pick",)), random.Random(s), "slot", variety=0.55).text == "my custom pick"
    )
    assert hits >= 5, f"user's own variant buried at default variety ({hits}/200)"

    pinned = P.Choice(values=("typical_0", "unusual_4"))
    p_hits = Counter(
        P.pick(pool, {}, pinned, random.Random(s), "slot", variety=0.0).text for s in range(200)
    )
    assert p_hits["typical_0"] >= 70 and p_hits["unusual_4"] >= 70


# --------------------------------------------------------------------------- Part C: bucketing, config & plumbing

def test_variety_bucketing_and_write_time_config_interpolation():
    """Variety clamps to [0, 1], quantizes into 5 coarse buckets (default 0.55 = empty mark),
    and scales temperature, tier weights, mismatch_relax, decay_k, typical_share, and rules."""
    assert V.clamp_variety(None) == V.DEFAULT_VARIETY == 0.55
    assert V.clamp_variety(-1.0) == 0.0
    assert V.clamp_variety(2.5) == 1.0

    # Bucket boundaries match frontend varietyBucket()
    assert V.variety_bucket(0.0) == 0.0 and V.variety_mark(0.0) == "0.00"
    assert V.variety_bucket(0.10) == 0.0
    assert V.variety_bucket(0.25) == 0.25 and V.variety_mark(0.25) == "0.25"
    assert V.variety_bucket(0.45) == 0.55 and V.variety_mark(0.45) == ""
    assert V.variety_bucket(0.55) == 0.55 and V.variety_mark(0.55) == ""
    assert V.variety_bucket(0.65) == 0.55 and V.variety_mark(0.65) == ""
    assert V.variety_bucket(0.80) == 0.8 and V.variety_mark(0.80) == "0.80"
    assert V.variety_bucket(0.95) == 1.0 and V.variety_mark(0.95) == "1.00"

    c0 = V.variety_config(0.0)
    c55 = V.variety_config(0.55)
    c1 = V.variety_config(1.0)
    assert c0.temperature == pytest.approx(0.25)
    assert c55.temperature == pytest.approx(0.65)
    assert c1.temperature == pytest.approx(1.10)
    assert c0.typical_share_for(0.25) > c55.typical_share_for(0.25) > c1.typical_share_for(0.25)
    assert c0.decay_k < c55.decay_k < c1.decay_k
    assert c0.mismatch_relax < 0.0 and c55.mismatch_relax == 0.0 and c1.mismatch_relax > 0.7
    assert c0.tier_weights["typical"] > c0.tier_weights["unusual"] * 50
    assert c1.tier_weights["unusual"] >= c1.tier_weights["typical"]

    # Default rules drop "including uncommon but real choices"; 0.0 and 1.0 carry distinct guidance
    sys_0 = V.system_text(variety=0.0)
    sys_55 = V.system_text(variety=0.55)
    sys_1 = V.system_text(variety=1.0)
    assert "including uncommon but real choices" not in sys_55
    assert sys_0 != sys_55 and sys_1 != sys_55


def test_pool_key_and_slot_key_quantize_by_write_bucket():
    """Fine slider tweaks inside a bucket share the exact same pool/entry key; crossing a bucket
    yields a distinct pool/entry key."""
    k_none = P.pool_key("m", "doorway", "a <doorway>", [])
    k_45 = P.pool_key("m", "doorway", "a <doorway>", [], variety=0.45)
    k_55 = P.pool_key("m", "doorway", "a <doorway>", [], variety=0.55)
    k_65 = P.pool_key("m", "doorway", "a <doorway>", [], variety=0.65)
    k_00 = P.pool_key("m", "doorway", "a <doorway>", [], variety=0.0)
    k_10 = P.pool_key("m", "doorway", "a <doorway>", [], variety=1.0)
    assert k_none == k_45 == k_55 == k_65
    assert len({k_00, k_55, k_10}) == 3

    sk_none = S._key("t", "a <doorway>", "m", {}, ())
    sk_60 = S._key("t", "a <doorway>", "m", {}, (), variety=0.60)
    sk_00 = S._key("t", "a <doorway>", "m", {}, (), variety=0.0)
    sk_10 = S._key("t", "a <doorway>", "m", {}, (), variety=1.0)
    assert sk_none == sk_60
    assert len({sk_00, sk_none, sk_10}) == 3


def test_pool_writer_records_typicality_and_uses_variety_temperature(tmp_path):
    """PoolWriter passes bucketed temperature to ask() and stores typical/score/turn on variants."""
    temps: List[float] = []

    async def fake_ask(messages, project_id, max_tokens, temperature=0.8):
        temps.append(temperature)
        user = messages[-1]["content"]
        lines = [ln for ln in user.splitlines() if ln and ln[0].isdigit() and ". " in ln]
        n = len(lines) or 10
        start = int(lines[0].split(".", 1)[0]) if lines else 1
        return "\n".join(json.dumps({"n": start + i, "text": f"young East Asian woman variant {start + i}"}) for i in range(n))

    async def go():
        prompt = "portrait of a <young East Asian woman>"
        sl = V.Slot(
            words="young East Asian woman",
            prompt=prompt,
            span=(14, len(prompt)),
            kind="person",
        )
        seeds = V.person_seeds(gender=["woman"], ideas=[("person.hair_color", None)])
        w = P.PoolWriter(P.VariantStore(tmp_path), ask=fake_ask)
        w.attach()

        k0 = P.pool_key("m", sl.words, sl.prompt, [], variety=0.0)
        w.submit(P.Job(k0, sl, seeds, model="m", variety=0.0))
        await w.drain()
        temps_0 = list(temps)
        temps.clear()

        k1 = P.pool_key("m", sl.words, sl.prompt, [], variety=1.0)
        w.submit(P.Job(k1, sl, seeds, model="m", variety=1.0))
        await w.drain()
        temps_1 = list(temps)

        assert temps_0 and all(t == pytest.approx(0.25) for t in temps_0)
        assert temps_1 and all(t == pytest.approx(1.10) for t in temps_1)

        vs0 = w.store.variants(k0)
        assert len(vs0) == V.N_PERSON
        assert all("turn" in v for v in vs0)
        assert any(v.get("typical") for v in vs0)
        assert all("score" in v for v in vs0)

    asyncio.run(go())


def test_generation_signatures_respect_continuous_variety():
    """hot_draw_signature tracks exact continuous variety so fine slider tweaks take effect
    immediately; _fluent_variety reads program.variety or top-level variety."""
    po_55 = {"variety": 0.55, "program": {"enabled": True, "variety": 0.55, "choices": {}}}
    po_60 = {"variety": 0.60, "program": {"enabled": True, "variety": 0.60, "choices": {}}}
    assert _fluent_variety(po_55) == pytest.approx(0.55)
    assert _fluent_variety(po_60) == pytest.approx(0.60)
    assert _fluent_variety({"variety": 0.2}) == pytest.approx(0.2)
    assert _fluent_variety({}) is None

    entry = {"key": "k1", "version": "slots-1", "slots": []}
    sig_55 = hot_draw_signature(entry, pins={}, edits={}, chosen={}, profile_id="p", project_id=None, variety=0.55)
    sig_60 = hot_draw_signature(entry, pins={}, edits={}, chosen={}, profile_id="p", project_id=None, variety=0.60)
    sig_none = hot_draw_signature(entry, pins={}, edits={}, chosen={}, profile_id="p", project_id=None, variety=None)
    assert sig_55 == sig_none
    assert sig_55 != sig_60
