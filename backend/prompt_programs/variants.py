"""The variant writer: a slot's values are variants of the user's words, written by the model.

    <dominant young woman> standing in her living room in <clothing slightly open in the front>

A slot is an area of the prompt where the user wants variety. Its value is one variant: a
specific, concrete take that keeps the slot's words, never a replacement for them. The pool is
written by one chat session per pool, reasoning off: the system prompt, a first user turn (the
whole prompt with the slot marked, the kept words, the rules, that turn's per-variant seed
lines), the model's reply, then "write N more" turns of TURN variants, each with its own seed
lines, so every turn sees what the pool holds. A first write is about 30 variants (40 for a
person); top-ups, picks and More like these are 20 more, each one more turn or two of the same
session. The reply is one JSON object per variant, read from the stream as each object closes
(ObjectReader) and checked at once, so the first variant shows in under a second. A turn joins
the log only with its survivors, and only when it kept at least half (a session copies its own
first mistake into every later turn). The pool is stored and drawn from with no model call per
image (variant_pools.py).

- Words. A variant keeps every word of the slot exactly, except its category word, which the
  reader names ("clothing" in "clothing slightly open in the front") and which the variant may
  replace with a kind of it ("a white cardigan slightly open in the front"), still one of it and
  never a neighboring thing (a cove for a beach), or keep with words of its own. A person has no
  category word. Code checks the kept words verbatim, as runs of words, structurally.
- Seeds. The vocabulary seeds the writer instead of supplying the output: per variant, random
  ideas from the slot's lists on its seed line (the writer may reject one that can't be true or
  doesn't suit), one list value per variant as its core for a slot bound to one list, and for a
  person a descent per variant (drawn by the place mix, places.py: its look is given, its word
  written in where it reads naturally, left out where it can't be true), plus their gender and
  an age. Long lists are never shown to the model; a list of SHORTLIST values or fewer is shown
  whole.
- Checks. A variant that copies the prompt around the slot, another slot's markup or an article
  the prompt already has is repaired; then it must keep the words, add something and stay
  short, and carry a descent the user picked. A variant failing a check is dropped and counted,
  never an error. A variant records its descent seed only when its text carries the word.
- Minors (stimma-plans MINORS_POLICY.md). A person is pinned a child, a teenager or an adult by
  the natural reading of the whole prompt (ages.py, seeding.narrow_seeds), an adult when vague.
  When anyone in the prompt reads child or teenager, every slot of it draws no adult-only seed and
  its writer is told; a child or a teenager is seeded with their stage's ages (on the seed line)
  and child words for who they are, never an adult's.

This module makes calls and checks replies; it stores nothing. `ask` is injected: the app's chat
model (ask_writer, streamed through stream_writer where the provider can stream, else whole
replies) or a fake in tests. Every streamed turn has a first-token, a stall and an overall
deadline, enforced here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import random
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

from core.logging import get_logger

log = get_logger(__name__)

VARIANTS_VERSION = "variants-42"   # variants-42: a person whose hair the prompt states in any way develops no hair and is told to write nothing more about it; jewelry, piercings and glasses are each named with what and where they are or left out, never a bare "studs", and no face piercing unless the prompt asks. variants-41: the writer decides what a variant says and the checks look only at form: no variant is dropped for leaving out or rewording a kept word ("Porsche 911" for "sports car", "oak" for "wooden"), a gender or a descent, and every seed it was given is recorded unless it listed that seed under "rejected"; a person says their gender in a word of its own the way natural English does ("male barista", "trans woman nurse"), a man as plainly as a woman, the seed line giving it unquoted (gender: man), never "barista man"; kept words reach the writer with the capitals the user typed; a word naming no more than someone ("person") may be the category, which a variant says as who they are. variants-40: a person slot's kept words ("barista") come with how to say the gender: the seed line's own word ("man", "woman") beside them, never "male" or "female" before them (a local model wrote "male barista" for every variant and all 40 were dropped), and the retry after a turn that left out gender names the kept words again (its "man" alone stood in for "barista"); a variant that leaves out a gender nobody picked is kept, its gender unrecorded, as a variant that leaves out its descent is. variants-39: on a person slot with kept words ("nurse") every turn, later ones too, says them again after its seed lines, and each seed line that names who the person is opens with them ('"nurse" who is "Japanese", gender: "man"'): a bare gender noun stood in for the role noun and the whole turn copied it. variants-38: a part the reader reads as the user's description of what to write (brief) keeps none of its words: each variant is one concrete thing that fits it, spread across the options it names, saying nothing of what it rules out; a variant that copies the whole description is dropped. variants-37: answered question notes substitute {words}; person clothes and clothes_part carry explicit writer notes; opening person turns omit unnarrowed outfits. variants-36: continuous 0.0-1.0 variety dial (temperature, tier weights, mismatch relaxation, soft frequency decay on natural-prior traits, typical share, rule phrasing), per-variant descent/age context re-weighting, N_OTHER 20, and per-variant typicality metadata. variants-35: a person whose looks the prompt states is told them on their turn (the stated question's note), keeps them and leaves them unsaid, the rest of their look still varied. variants-34: each reply opens with what the prompt fixes that a variant could contradict ({"fixed"}), variety stays inside it (details, materials, parts and textures when fitting choices run short), every later turn quotes that line back, and an idea that contradicts anything the prompt states, about the picture or this very part, is rejected, what it states about the part left out of the variant. variants-33: a person whose face is another part of the prompt (reader: face_part) develops no face and no age-showing aspect, and is told to describe none of their face; a kind's answered question may carry its own line for the writer (its "note"). variants-32 (variants-27 to -31 were unlanded drafts of it): a whole camera is one description of how the photograph was taken (its kind of photo and light drawn per variant beside a deep-focus lens, a framing or a film idea, 8 to 16 words, no stock AI-photo looks), and a face is one whole face (pieces of three or four parts per variant, said in plain words), as the lists bound to a slot may now say (vocab "writer": {"note", "pieces"}); a face's pieces no one notices (nostrils, pores) are drawn only when asked, and a young prompt's extra face pieces fit its life stage. variants-26: a kind part's variants stay members of the kind its words name, every word of them still true: a category word becomes a more specific kind of itself or stays with words of its own added, never a neighboring thing, every later turn is reminded so, and an idea that would make the part something else is rejected. variants-25: a named thing the user chose to vary is written as other real members of the kind the reader says it is one of (kind_of), each with a few words showing it, none of its words kept, one that still has its words as a run dropped, in a first write of 30; one specific thing is never a narrower kind its words don't name (a forced flesh-out of "fox" wrote "fennec fox"). variants-24: a person is only who they are and how they look: no action, pose, held thing or scene (posture and carried things are no longer aspects; hair and worn accessories are, typical dress has no gear), and a person whose clothes the picture hides is told to describe none. variants-23: one specific thing is told each variant adds words of its own (a bare name was written back 10 of 10). variants-22: a part naming one specific thing is written as that thing every time: its words kept as typed, capitals and all, no member seeds, its state, condition, angle, moment, details and surroundings varied. variants-21: trans and non-binary genders are drawn only when the words ask for them (gender shares 0); the writer's worked example seeds no gender. variants-20: a typical-dress variant develops its dress alone, from any headwear down, shown no list and no grooming aspect (a short list is dealt out across the other variants instead of shown whole), and is two thirds of a person whose role and place imply their dress; a session started again after a turn that left out gender is told so; a list shown whole has its colors filled in; a camera part whole is how the picture is taken, never a device. variants-19: a typical-dress variant puts on the headwear people like them typically wear and leaves their hair unsaid. variants-18: a young prompt's every slot drops adult-only seeds and is told a child is in the picture; a child is seeded with their age and child words. variants-17: the writer is told each kind's rules from its vocabulary data, in the kinds' order; a heritage may come with its look. variants-16: a couple, a family and a group are written as such (who a couple is drawn by its list, one shared heritage); a third of a person's variants wear what is typical for who and where they are; light is described as light; a camera part is how the picture is taken. variants-15: one streamed session per pool, a turn joins the log only when it kept half; a list too short for cores is shown whole; a fragment cut at markup is dropped; a variant's descent seed may stand inside the kept words. variants-14: a variant cut at the next slot's markup drops its copy of the words up to it ("grandmother with"). variants-13: a variant that is an article or determiner alone is dropped (stored pools hold "a"). variants-12: a free slot's idea lists are narrowed by its words (stored pools hold a tractor for "sports car"); a gender needs only the words that tell it from the others its words allow. variants-11: a descent is written in only where it can be true (a picked one still must be); look ideas come per variant on its seed line. variants-10: a/an set right when stored. variants-9: a person's look ideas fit their age. variants-8: light seeded by ideas, held to the place. variants-7: people vary their shape; age shows only where open. variants-6: worked person examples, fuller people. variants-5: a person is authored, two aspects per variant; gender must be stated; cores the pool has come last. variants-4: a variant drops its article after a determined phrase. variants-3: the writer is shown the words around the slot and continues the phrase. variants-2: an age seed only where the words leave age open; a copied single word is cut
N_PERSON = 40          # the first write for a person
N_OTHER = 20           # the first write for anything else (2 turns of 10; lazy top-up writes more when drawn down)
TOPUP = 20             # a top-up, and More like these
MIN_POOL = 12          # a first write that keeps fewer asks more turns (MORE_TURNS), then once more later
MORE_TURNS = 3         # at most this many turns past a first write's planned ones, while it is under MIN_POOL
TURN = 10              # variants a session's turn asks for: the first 5 in about 2 s, the next turn under 1 s later
COMPACT_AT = 100       # past this many variants in its log, a session sends a compact list of the middle
COMPACT_CHARS = 8000   # at most this much of that list (about 2k tokens)
MAX_ADDED_WORDS = 30   # words a variant may add to the kept words
MAX_ADDED_PEOPLE = 45  # the same for a part that names several people (Seeds.people): a few words each
SHORTLIST = 7          # a list this short is shown to the writer whole
HAVE_SHOWN = 80        # the pool's latest texts a fresh first turn over a pool is told it already has
WRITE_TOKENS = 4500    # the reply budget for 40 variants of about 20 words, with no reasoning
FIRST_TOKEN_SECONDS = 30.0   # a turn's first text, at most (measured: 0.2-0.6 s warm, 4.4 s for a cold 15k-token log)
STALL_SECONDS = 20.0         # between two texts of a streamed turn, at most
TURN_SECONDS = 120.0         # one turn, at most (a turn of 10 takes 3-7 s on a local model, a person ~10 s)
DEFAULT_VARIETY = 0.55       # the sweet spot: natural priors, grounded everyday choices, genuine variety
WRITE_TEMPERATURE = 0.65     # default LLM temperature at DEFAULT_VARIETY

AGE = "person.age_band"   # the age list (vocab.AGE_LIST): the minors rules read it, so it is the engine's
STAGE = "life_stage"   # the age list's facet the picker browses it by (baby, child, teen, young adult, ...)


def clamp_variety(v: Any) -> float:
    """Clamp a continuous variety value to [0.0, 1.0], falling back to DEFAULT_VARIETY."""
    if v is None or isinstance(v, bool):
        return DEFAULT_VARIETY
    try:
        f = float(v)
    except (TypeError, ValueError):
        return DEFAULT_VARIETY
    if math.isnan(f) or math.isinf(f):
        return DEFAULT_VARIETY
    return max(0.0, min(1.0, f))


VARIETY_BUCKETS = (0.0, 0.25, 0.55, 0.8, 1.0)


def variety_bucket(v: Any) -> float:
    """Quantize variety into 5 coarse pool write buckets (0.0, 0.25, 0.55, 0.8, 1.0) so fine
    slider adjustments steer draw-time weighting immediately without spamming LLM rewrites, while
    the default 0.55 lands squarely on its own bucket."""
    f = clamp_variety(v)
    if f < 0.125:
        return 0.0
    if f < 0.375:
        return 0.25
    if f < 0.675:
        return 0.55
    if f < 0.875:
        return 0.8
    return 1.0


def variety_mark(v: Any) -> str:
    """Stable key mark for a variety write bucket, empty for the default bucket so default keys
    stay compact."""
    b = variety_bucket(v)
    return "" if b == variety_bucket(DEFAULT_VARIETY) else f"{b:.2f}"


def _lerp3(v: float, lo: float, mid: float, hi: float, pivot: float = DEFAULT_VARIETY) -> float:
    """Piecewise linear interpolation through (0.0, lo), (pivot, mid), (1.0, hi)."""
    if v <= pivot:
        t = v / pivot if pivot > 0 else 0.0
        return lo + (mid - lo) * t
    t = (v - pivot) / (1.0 - pivot) if pivot < 1.0 else 1.0
    return mid + (hi - mid) * t


@dataclass(frozen=True)
class VarietyConfig:
    """Write-time levers derived smoothly from continuous variety in [0.0, 1.0]."""
    variety: float
    temperature: float
    tier_weights: Dict[str, float]
    mismatch_relax: float   # [-1.0, 1.0]: -1 stricter priors, 0 vocab baseline, +1 near-uniform rare priors
    decay_k: float          # soft frequency decay w /= (1 + k * count) on natural-prior traits
    rule_mode: str          # "conservative" | "balanced" | "wild"

    def typical_share_for(self, base: float) -> float:
        """Scale a kind's typical-dress share: higher at low variety, lower at high variety."""
        hi_share = max(base, 0.75)
        lo_share = min(base, 0.10)
        return max(0.0, min(1.0, _lerp3(self.variety, hi_share, base, lo_share)))


def variety_config(variety: Any = DEFAULT_VARIETY) -> VarietyConfig:
    """Compute write-time parameters for a continuous variety value in [0.0, 1.0]."""
    v = clamp_variety(variety)
    temp = round(_lerp3(v, 0.25, 0.65, 1.10), 4)
    tiers = {
        "typical": round(_lerp3(v, 1.0, 1.0, 0.60), 4),
        "plausible": round(_lerp3(v, 0.02, 0.20, 1.00), 4),
        "unusual": round(_lerp3(v, 0.001, 0.025, 1.40), 4),
    }
    if v <= DEFAULT_VARIETY:
        relax = -(1.0 - v / DEFAULT_VARIETY)
    else:
        relax = ((v - DEFAULT_VARIETY) / (1.0 - DEFAULT_VARIETY)) ** 1.5
    decay_k = round(_lerp3(v, 0.0, 0.08, 1.5), 4)
    mode = "conservative" if v <= 0.25 else "wild" if v >= 0.80 else "balanced"
    return VarietyConfig(variety=v, temperature=temp, tier_weights=tiers, mismatch_relax=round(relax, 4),
                         decay_k=decay_k, rule_mode=mode)

# askable chat model: (messages, project_id, max_tokens, temperature) -> reply text. One that can
# stream also has `.stream(messages, project_id, max_tokens, temperature)`: an async iterator of
# text deltas that raises llm_http.StreamUnsupported (before any) where it can't.
Ask = Callable[..., Awaitable[str]]


async def ask_writer(messages: List[Dict[str, Any]], project_id: Optional[int], max_tokens: int,
                     temperature: float = WRITE_TEMPERATURE) -> str:
    """One plain completion from the chat model Fluent reads prompts with, reasoning off."""
    from llm import llm_complete_text
    from llm_correlation import llm_correlation_context
    from llm_resolver import get_effective_llm_config

    cfg = await get_effective_llm_config("tool_assistant", project_id)
    with llm_correlation_context("prompt-program"):
        return await llm_complete_text(config=cfg, messages=messages, max_tokens=max_tokens, temperature=temperature,
                                       enable_thinking=False, retry_reasoning=False)


async def stream_writer(messages: List[Dict[str, Any]], project_id: Optional[int], max_tokens: int,
                        temperature: float = WRITE_TEMPERATURE):
    """ask_writer streamed: the reply's text deltas, reasoning off, the log marked cacheable (its
    prefix is the same from turn to turn). Raises llm_http.StreamUnsupported before any delta where
    the configured provider can't stream here."""
    from llm import llm_stream_text
    from llm_correlation import llm_correlation_context
    from llm_resolver import get_effective_llm_config

    cfg = await get_effective_llm_config("tool_assistant", project_id)
    with llm_correlation_context("prompt-program"):
        async with contextlib.aclosing(
            llm_stream_text(cfg, messages, max_tokens=max_tokens, temperature=temperature,
                            enable_thinking=False, cacheable=True)
        ) as stream:
            async for delta in stream:
                yield delta


ask_writer.stream = stream_writer   # type: ignore[attr-defined]


# --------------------------------------------------------------------------- words, structurally

_TOKEN = re.compile(r"[\w']+")


def tokens(text: str) -> List[str]:
    """A text's words, lowercased; a hyphen or any punctuation separates them."""
    return _TOKEN.findall(str(text).replace("’", "'").lower())


def _run_at(hay: Sequence[str], run: Sequence[str]) -> int:
    """Where `run` first stands in `hay` as consecutive words, or -1."""
    n = len(run)
    if not n:
        return 0
    for i in range(len(hay) - n + 1):
        if list(hay[i:i + n]) == list(run):
            return i
    return -1


def has_run(text: str, words: str) -> bool:
    """`words` stand in `text` as consecutive whole words (case, punctuation and hyphens aside)."""
    return _run_at(tokens(text), tokens(words)) >= 0


def valid_category(words: str, category: Any, kind: str = "") -> str:
    """The reader's category word for a slot as the writer takes it: a run of the slot's own
    words, "" for anything that isn't one. Which words those are is the reader's call, by its kind's
    guidance (a person keeps all their words, but "person" names no more than someone). `kind` is
    kept for callers. Structure only."""
    if not isinstance(category, str) or not tokens(category):
        return ""
    return category.strip() if _run_at(tokens(words), tokens(category)) >= 0 else ""


def kept_chunks(words: str, category: str = "", exact: bool = False) -> List[str]:
    """The runs of the slot's words a variant must keep: all of them with no category word,
    else what stands before and after it (none when the whole slot is its category). A run's
    leading article is no part of it: a variant says the phrase whole, so "a woman" may become
    "a 40-year-old Welsh woman" (a possessive, "my dog", is kept). `exact`: the runs as the user
    typed them, capitals and punctuation within them kept ("abandoned McDonald’s"), for a part
    naming one specific thing; else its words with the capitals the user typed ("elderly African
    man"). Structure only."""
    if exact:
        found = list(_TOKEN.finditer(str(words).replace("’", "'")))
        if len(found) > 1 and found[0].group(0).lower() in _ARTICLES:
            found = found[1:]
        return [str(words)[found[0].start():found[-1].end()]] if found else []
    typed = _TOKEN.findall(str(words).replace("’", "'"))
    wt = [w.lower() for w in typed]
    ct = tokens(category)
    at = _run_at(wt, ct) if ct else -1
    runs = [typed] if at < 0 else [typed[:at], typed[at + len(ct):]]
    out = []
    for i, x in enumerate(runs):
        if i == 0 and x and x[0].lower() in _ARTICLES and (len(x) > 1 or len(runs) > 1):
            x = x[1:]   # "a" before a category word cut out ("a person") is no word to keep
        if x:
            out.append(" ".join(x))
    return out


# --------------------------------------------------------------------------- seeds

@dataclass(frozen=True)
class Bank:
    """A list seeds are drawn from: its values with their draw weights."""
    list_id: str
    label: str
    values: Tuple[Tuple[str, float], ...]

    def texts(self) -> List[str]:
        return [t for t, _ in self.values]

    def only(self, keep: Sequence[str]) -> Optional["Bank"]:
        want = set(keep)
        vals = tuple((t, w) for t, w in self.values if t in want)
        return replace(self, values=vals) if vals else None


def bank(list_id: str, narrowed: Optional[Sequence[str]] = None, *, minor: bool = False,
         stated: Optional[Dict[str, Sequence[str]]] = None) -> Optional[Bank]:
    """A vocabulary list as a seed bank: its pool (vocab.Leaf.pool_values: opt-in values only when
    narrowing asked for them, adult-only values left out for a person who may be under 18),
    narrowed to `narrowed` when given, weighted by what the prompt states of the scene (`stated`:
    {context facet: families}, narrow.stated_context). A value held for want of a setting (a light
    that places the scene outdoors: `context.takes.<facet>.unstated: "opt_in"`) is no seed unless
    the prompt states that setting or the slot's words asked for it (narrowing kept it out of a
    smaller subset). None for an unknown list or one nothing is left of."""
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(list_id)
    if leaf is None or (narrowed is not None and not list(narrowed)):
        return None
    drawn, _ = leaf.pool_values(allowed=list(narrowed) if narrowed is not None else None, minor=minor)
    asked = set(narrowed or ())
    pairs = [(v.text, v.weight) for v in drawn if v.weight > 0 and (not v.marked or v.text in asked)]
    whole = {v.text for v in leaf.eligible()}
    if leaf.takes and not (asked and asked < whole):   # the words didn't pick these values out
        context = [(f, tuple((stated or {}).get(f, ()))) for f in sorted(leaf.takes)]
        pairs = [(t, w) for t, w in leaf.weigh(pairs, context) if w > 0]
    return Bank(leaf.id, leaf.label, tuple(pairs)) if pairs else None


def opt_in_who() -> Set[str]:
    """Every opt-in value of the kinds' who lists and their stage lists (trans woman, trans girl,
    non-binary teenager): who a person is drawn as only when asked."""
    from prompt_programs.vocab import vocabulary
    vocab = vocabulary()
    ids = {lid for k in vocab.ordered_kinds() for r in k.draws if r.role == "who"
           for lid in ([r.list] if isinstance(r.list, str) else []) + list((r.stages or {}).values())}
    return {v.text for lid in ids for leaf in [vocab.get(lid)] if leaf is not None for v in leaf.values if v.opt_in}


def asked_who(list_id: str, narrowed: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Who a person may be drawn as from their words' narrowing of the who list (a gender): an
    opt-in value (trans woman, non-binary person: share 0) only when the words picked out opt-in
    values alone ("a trans woman"), never beside a value drawn unasked ("woman" kept with "trans
    woman"), where it would outdraw it. None stays None (the whole list, opt-in values aside)."""
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(list_id)
    if narrowed is None or leaf is None:
        return None if narrowed is None else list(narrowed)
    opt_in = {v.text for v in leaf.values if v.opt_in}
    common = [t for t in narrowed if t not in opt_in]
    return common or list(narrowed)


def age_years(text: str) -> int:
    """An age list value's years ("34-year-old": 34, "newborn": 0), for showing a stage's span."""
    m = re.match(r"(\d+)-year-old$", text.strip())
    return int(m.group(1)) if m else 0


def allowed_ages(fits: Optional[Sequence[str]] = None, minor: Sequence[str] = ()) -> List[str]:
    """The ages a person may be seeded with, in list order: what narrowing kept of the age list
    (`fits`; None while it isn't there or when it failed: every adult age) and the ages under 18
    the minors rules allow them (`minor`: Seeds.minor, seeding's record["minor"])."""
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(AGE)
    if leaf is None:
        return []
    allowed = set(fits) if fits is not None else {v.text for v in leaf.values if not v.opt_in}
    allowed |= set(minor)
    return [v.text for v in leaf.values if v.text in allowed]


def year_ages(years: Sequence[int]) -> List[str]:
    """The age list's values for single years (24: "24-year-old", 0: "newborn"), in list order."""
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(AGE)
    want = set(years)
    return [v.text for v in leaf.values if age_years(v.text) in want] if leaf is not None else []


def age_stages(fits: Optional[Sequence[str]] = None, minor: Sequence[str] = ()) -> Dict[str, List[str]]:
    """A person's ages by life stage: {stage: the ages in it they may be seeded with}, in the age
    list's stage order, only stages with any. Their ages are what narrowing kept of the age list
    (`fits`; None while it isn't there or when it failed: every adult age) and the ages under 18
    the minors rules allow them (`minor`: Seeds.minor, seeding's record["minor"]). A stage that
    holds an age under 18 (child, teen) is there only when the minors rules already allow them one,
    so a pick never widens who may be under 18 (stimma-plans MINORS_POLICY.md)."""
    from prompt_programs.vocab import minor_ages, vocabulary
    leaf = vocabulary().get(AGE)
    if leaf is None:
        return {}
    allowed = set(allowed_ages(fits, minor))
    may_minor = bool(minor_ages(sorted(allowed)))
    by: Dict[str, List[Any]] = {str(st): [] for st in leaf.local_facets.get(STAGE, ())}
    for v in leaf.values:
        for st in v.tags.get(STAGE) or ():
            by.setdefault(str(st), []).append(v)
    out: Dict[str, List[str]] = {}
    for st, vals in by.items():
        if not may_minor and any(v.minor for v in vals):
            continue
        ages = [v.text for v in vals if v.text in allowed]
        if ages:
            out[st] = ages
    return out


def stages_of(age: Any) -> Tuple[str, ...]:
    """The life stages of one age list value (a variant's recorded age seed); () for none."""
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(AGE)
    v = leaf.value(age) if leaf is not None and isinstance(age, str) and age else None
    return tuple(str(x) for x in (v.tags.get(STAGE) or ())) if v is not None else ()


@dataclass(frozen=True)
class Pins:
    """Seeds the user picked for a person: descent values, world regions (any descent in them),
    genders, ages as life stages (age_stages) and single years: any of the picked stages or
    years. They restrict the banks of the next writes and filter what is drawn."""
    descent: Tuple[str, ...] = ()
    regions: Tuple[str, ...] = ()
    gender: Tuple[str, ...] = ()
    age: Tuple[str, ...] = ()       # life stages
    years: Tuple[int, ...] = ()     # single years of age (0: a newborn)

    def __bool__(self) -> bool:
        return bool(self.descent or self.regions or self.gender or self.age or self.years)

    def ages(self, fits: Optional[Sequence[str]] = None, minor: Sequence[str] = ()) -> List[str]:
        """The age values picked that a person may be (allowed_ages, age_stages): the picked
        stages' ages and the picked years, in list order; [] when none is picked or none fits."""
        if not (self.age or self.years):
            return []
        from prompt_programs.age_bands import bands
        stages = {**age_stages(fits, minor), **bands(fits, minor)}
        allowed = set(allowed_ages(fits, minor))
        want = {a for st in self.age for a in stages.get(st, ())} | {a for a in year_ages(self.years) if a in allowed}
        return [a for a in allowed_ages(fits, minor) if a in want]

    def descents(self) -> Optional[List[str]]:
        """The heritage values picked (a region as every value in it, of whichever heritage list
        is browsed by it: descent's world regions, a pack's clan lines), or None when none are."""
        if not (self.descent or self.regions):
            return None
        from prompt_programs.vocab import vocabulary
        vocab = vocabulary()
        out = list(self.descent)
        if self.regions:
            want = set(self.regions)
            for lid in vocab.heritage_lists():
                leaf = vocab.get(lid)
                if leaf is not None and leaf.browse:
                    out += [v.text for v in leaf.values if want & {str(x) for x in v.tags.get(leaf.browse) or ()}]
        return list(dict.fromkeys(out))

    def to_dict(self) -> Dict[str, List[str]]:
        return {k: list(v) for k, v in (("descent", self.descent), ("regions", self.regions),
                                        ("gender", self.gender), ("age", self.age), ("age_years", self.years)) if v}


@dataclass(frozen=True)
class Seeds:
    """What one slot's writes are seeded with, by the roles its kind's draw rules declare
    (kinds.ROLES; vocab/kinds/*.json)."""
    descent: Optional[Bank] = None        # the heritage role: one per variant, its look given, its word where it can be true
    descent_pinned: bool = False          # the heritages are the user's picks: each must appear
    descent_context: Tuple[str, ...] = () # stated single heritage(s) whose context tags still weight look ideas when descent is None
    gender: Optional[Bank] = None         # the who role (a gender, who a couple is): one per variant, told
    gender_fits: Optional[Tuple[str, ...]] = None   # what the words allow of it (None: not narrowed); picks don't change it
    age: Optional[Bank] = None            # the age role: one per variant, told, only where the words leave it open
    age_fits: Optional[Tuple[str, ...]] = None   # a person's ages as narrowed by their words (None: not narrowed)
    core: Optional[Bank] = None           # the core role: one value per variant to build on
    spread: Optional[Bank] = None         # a core list too short for cores: shown whole
    ideas: Tuple[Bank, ...] = ()          # lists ideas are drawn from (the writer may reject them)
    each: Tuple[Tuple[str, Bank, str, str], ...] = ()   # the each role: (label, bank, say, show), one value per variant
    minor: Tuple[str, ...] = ()           # the ages under 18 the person is (a child or a teenager)
    young: str = ""                       # the youngest stage in a young prompt ("child", "teenager"): no adult-only seed, and the writer is told
    aspects: Optional[Any] = None         # kinds.Aspects: what each variant develops (a person's)
    dropped: Tuple[str, ...] = ()         # aspects this slot leaves out (what they wear, when the prompt says it)
    drop_if_none: Tuple[Tuple[str, str], ...] = ()   # (aspect, role): left out when that role seeds nothing
    typical: bool = False                 # the aspects' typical share applies to this slot
    typical_share: Optional[float] = None # the share for this reading (Aspects.typical_share; None: the declared one)
    place: Optional[Tuple[Tuple[str, str], ...]] = None   # the heritage's place context (places.py), as items
    heritage_list: str = ""               # the list the heritage role draws from (picks outside the bank)
    who_list: str = ""                    # the list the who role draws from
    who_label: str = "gender"             # the who role's label on a seed line
    who_say: str = "short"                # "short": the value's short form; "value": the value
    notes: Tuple[str, ...] = ()           # the chosen options' and answered questions' lines for the writer's turn (several people, a face elsewhere)
    room: int = 0                         # words a variant may add (0: MAX_ADDED_WORDS)
    second: float = 0.0                   # the share of variants whose second person gets a heritage of their own
    one: bool = False                     # the part names one specific thing: no member of its kind is seeded
    gender_pinned: bool = False           # the genders are the user's picks: each must appear
    folded: bool = False                  # seed narrowing folded into writer: writer may reject contradicting seeds

    @property
    def person(self) -> bool:
        """A slot whose variants develop aspects of who they are (a person)."""
        return self.aspects is not None

    @property
    def filtered(self) -> bool:
        """Adult-only values leave every list this slot draws (a child or teenager, or a young prompt)."""
        return bool(self.minor) or bool(self.young)

    def pinned(self, pins: Optional[Pins]) -> "Seeds":
        """The seeds with the user's picks: heritage and who drawn only from what was picked
        (what the words allow of it, else what was picked)."""
        if not pins:
            return self
        out = self
        picked = pins.descents()
        if picked is not None and (self.descent is not None or self.heritage_list):
            fits = self.descent.only(picked) if self.descent is not None else None
            if fits is None and self.heritage_list:
                fits = bank(self.heritage_list, picked, minor=self.filtered)
                if fits is not None:
                    from prompt_programs.places import weigh
                    fits = replace(fits, values=weigh(fits.values, dict(self.place or ()), self.heritage_list))
            out = replace(out, descent=fits, descent_pinned=True)
        if pins.gender and (self.gender is not None or self.who_list):
            # A pick is an ask: every value picked is drawn, opt-in ones too ("woman" and "non-binary
            # person" both, though the words' bank holds woman alone).
            fits = self.gender.only(pins.gender) if self.gender is not None else None
            out = replace(out, gender=bank(self.who_list or self.gender.list_id, pins.gender) or fits,
                          gender_pinned=True)
        if (pins.age or pins.years) and self.person:
            # Within what their words allow and the minors rules (age_stages), even where the words
            # state an age and no age is seeded unpinned: a picked age always shows in the variants.
            ages = pins.ages(self.age_fits, self.minor)
            picked = bank(AGE, ages, minor=self.filtered) if ages else None
            if picked is not None:
                out = replace(out, age=picked)
        return out


def kind_seeds(kind: Any, *, heritage: Optional[Tuple[str, Optional[Sequence[str]]]] = None, stated_descent: bool = False,
               who: Optional[Tuple[str, Optional[Sequence[str]]]] = None, ages: Optional[Sequence[str]] = None,
               age_role: bool = False, ideas: Sequence[Tuple[str, Optional[Sequence[str]]]] = (),
               cores: Sequence[Tuple[str, Optional[Sequence[str]]]] = (),
               each: Sequence[Tuple[Dict[str, Any], Optional[Sequence[str]]]] = (),
               stated: Optional[Dict[str, Sequence[str]]] = None, minor: Sequence[str] = (),
               answers: Optional[Dict[str, Any]] = None, place: Optional[Dict[str, str]] = None,
               young: str = "", one: bool = False, folded: bool = False,
               gender_pinned: bool = False) -> Seeds:
    """A slot's seeds by its kind (kinds.Kind) from its narrowed lists, role by role:
    `heritage`: (list, the values its words allow, None for the whole list), one per variant drawn
    by its context mix (places.py, `place`); `stated_descent`: the words state it, so a single
    value left needs no seed. `who`: (list, allowed values), one per variant by the list's shares.
    `ages`: the age narrowed by the words, None while that narrowing isn't there (no age is seeded
    then; a picked stage seeds one all the same, Seeds.pinned); `age_role`: the kind draws an age.
    `ideas`, `cores`, `each`: (list or rule, narrowed) per list. `stated`: what the prompt states of
    the scene (bank). `minor`: ages under 18 they may be besides their own. `answers`: the reading's
    answers, for the chosen options' notes, room and second heritage and the aspects' conditions.
    `one`: the part names one specific someone or something (reader: names "one"): no heritage,
    who, age, idea, core or each seeds and no chosen option's notes (a family's "names its
    members"), its aspects without those that would change who they are (aspects.one_drop) and
    no typical share; a child's or a teenager's ages (`minor`) still hold, for the minors line."""
    from prompt_programs.kinds import Kind
    from prompt_programs.vocab import minor_ages, vocabulary
    k: Kind = kind
    answers = dict(answers or {})
    minor = tuple(dict.fromkeys([*(minor_ages(list(ages)) if ages else ()), *minor]))
    filt = bool(minor) or bool(young)   # `young`: the youngest stage of a young prompt
    # Apply age context to the bank upfront ONLY when age is narrowed (not open across all adult
    # ages, which would collapse graying/life_stage across 18-90 and leak gray/thinning onto
    # 22-year-olds). Open age is applied per variant in draw_seeds() from each spec's drawn s.age.
    look = dict(stated or {})
    age_leaf = vocabulary().get(AGE)
    if ages and age_leaf is not None and not _open_age(ages):
        for facet in age_leaf.gives:
            fams = sorted({f for a in ages for f in (age_leaf.context_tags(a, facet) or ())})
            if fams:
                look[facet] = fams
    from prompt_programs.places import weigh
    d = bank(heritage[0], heritage[1], minor=filt) if heritage else None
    descent_ctx: Tuple[str, ...] = ()
    if d is not None and stated_descent and len(d.values) == 1:
        descent_ctx = tuple(d.texts())
        d = None   # their words name it already, but keep its context tags for draw_seeds()
    if d is not None:
        d = replace(d, values=weigh(d.values, place, heritage[0]))   # the context mix, within what their words allow
    notes, room, second = [], k.room, 0.0
    for q in k.questions:
        o = q.option(str(answers.get(q.key) or q.default)) if q.type == "choice" else None
        if o is not None:
            notes += [o.note] if o.note else []
            room = max(room, o.room)
            second = max(second, o.second_heritage)
        elif q.note and q.type != "stated" and _answered(answers.get(q.key)):
            val = answers.get(q.key)
            note_words = str(val.get("words") or "").strip() if isinstance(val, dict) else str(val or "").strip()
            notes.append(q.note.replace("{words}", note_words))   # an answered question's own line (clothes, clothes_part, face_part)
    # What the prompt states of how they look (seeding: answers "stated_<detail>"), named by the
    # details' own words on the stated question's line: kept as said, the rest still varied.
    looks = [(d[len("stated_"):], str(w)) for d, w in answers.items() if d.startswith("stated_") and str(w).strip()]
    stated_q = next((q for q in k.questions if q.type == "stated" and q.note), None)
    if looks and stated_q is not None:
        named = "; ".join(f"{k.details[d].about if d in k.details else d} \"{w}\"" for d, w in looks)
        notes.append(stated_q.note.replace("{looks}", named))
    who_rule = next((r for r in k.draws if r.role == "who" and isinstance(r.list, str)
                     and (who is None or r.list == who[0])), None)
    core = spread = None
    idea_banks = [b for b in (bank(lid, n, minor=filt, stated=look) for lid, n in ideas) if b is not None]
    core_banks = [b for b in (bank(lid, n, minor=filt, stated=stated) for lid, n in cores) if b is not None]
    if len(cores) == 1 and core_banks:
        if len(core_banks[0].values) >= k.first_write:
            core = core_banks[0]
        else:
            spread = core_banks[0]
    else:
        idea_banks += core_banks
    each_banks = tuple((str(r.get("label") or ""), b, str(r.get("say") or "value"), str(r.get("show") or ""))
                       for r, n in each for b in [bank(str(r["list"]), n, minor=filt, stated=stated)] if b is not None)
    asp = k.aspects
    dropped: List[str] = []
    drop_if_none: List[Tuple[str, str]] = []
    typical = False
    share: Optional[float] = None
    if one:
        notes, second = [], 0.0
        d = who = heritage = None
        descent_ctx = ()
        idea_banks, core, spread, each_banks = [], None, None, ()
        dropped += list(asp.one_drop) if asp is not None else []
    if asp is not None:
        for name, cond in asp.drop.items():
            if "no_draw" in cond:
                drop_if_none.append((name, str(cond["no_draw"])))
            if any(_answered(answers.get(x)) for x in cond.get("answered") or ()):
                dropped.append(name)
        if asp.typical and not one:
            typical = not any(_answered(answers.get(x)) for x in (asp.typical.get("unless") or {}).get("answered") or ())
            share = asp.typical_share(answers)
    return Seeds(descent=d, descent_context=descent_ctx, place=tuple(sorted(place.items())) if place else None,
                 heritage_list=heritage[0] if heritage else "",
                 gender=bank(who[0], asked_who(who[0], who[1])) if who else None, who_list=who[0] if who else "",
                 who_label=who_rule.label if who_rule else "gender", who_say=who_rule.say if who_rule else "short",
                 gender_fits=tuple(who[1]) if who and who[1] is not None else None,
                 # A child's or a teenager's age is always on their seed line, beside who they are, so a
                 # 10-year-old is never written as a man.
                 age=bank(AGE, ages, minor=filt) if age_role and ages is not None and (_open_age(ages) or minor) and not one
                 else None,
                 age_fits=tuple(ages) if ages is not None else None, minor=minor, young=young,
                 core=core, spread=spread, ideas=tuple(idea_banks), each=each_banks,
                 aspects=asp, dropped=tuple(dropped), drop_if_none=tuple(drop_if_none), typical=typical,
                 typical_share=share,
                 notes=tuple(notes), room=room, second=second, one=one, gender_pinned=gender_pinned, folded=folded)


def _answered(v: Any) -> bool:
    """Whether a reading's answer is given: words, a part's number, a list's id."""
    if isinstance(v, dict):
        return bool(v)
    return bool(str(v or "").strip()) and v is not False


def person_seeds(*, descent: Optional[Sequence[str]] = None, stated_descent: bool = False,
                 gender: Optional[Sequence[str]] = None,
                 ages: Optional[Sequence[str]] = None, ideas: Sequence[Tuple[str, Optional[Sequence[str]]]] = (),
                 stated: Optional[Dict[str, Sequence[str]]] = None, minor: Sequence[str] = (),
                 clothes_owned: bool = False, place: Optional[Dict[str, str]] = None,
                 people: str = "", gender_list: str = "", heritage: bool = True, young: str = "") -> Seeds:
    """The person kind's seeds (vocab/kinds/person.json) from explicit lists, as one person is
    seeded: the heritage from the human heritage list, the gender from the kind's first who list
    (`gender_list` for another: a couple's), an age. A shorthand over kind_seeds for scripts and
    tests; `clothes_owned`: the prompt says what they wear; `people`: the reading's answer for who
    the part names; `heritage`: False seeds none."""
    from prompt_programs.vocab import vocabulary
    k = vocabulary().kind("person")
    being = k.question("being")
    human = being.option(being.default) if being is not None else None
    who = gender_list or next((r.list for r in k.draws if r.role == "who" and isinstance(r.list, str)), "")
    return kind_seeds(k, heritage=(human.heritage, descent) if heritage and human and human.heritage else None,
                      stated_descent=stated_descent, who=(who, gender) if who else None, ages=ages, age_role=True,
                      ideas=ideas, stated=stated, minor=minor, place=place, young=young,
                      answers={**({"clothes": "as stated"} if clothes_owned else {}), **({"people": people} if people else {})})


def _open_age(ages: Sequence[str]) -> bool:
    """Whether a person's words leave their age open: narrowing kept every adult age ("chef",
    "person"). Words that state an age ("young woman", "elderly man", "a little girl") carry it, and
    a number beside them reads awkwardly; their narrowing still says who may be under 18."""
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(AGE)
    adults = {v.text for v in leaf.values if not v.opt_in} if leaf is not None else set()
    return bool(adults) and adults <= set(ages)


def list_seeds(lists: Sequence[Tuple[str, Optional[Sequence[str]]]], *, single: bool = False,
               minor: Sequence[str] = (), stated: Optional[Dict[str, Sequence[str]]] = None,
               n: int = N_OTHER, young: str = "", folded: bool = False) -> Seeds:
    """The seeds of a slot that isn't a person: (list, narrowed or None) per list it draws on.
    `single`: the slot is bound to that one list, which gives each variant its core when it holds
    at least `n` values (the pool's first write); a list with fewer is shown whole instead, with
    "spread the variants across these" (cores would repeat, and the writer copies a repeated
    core: 8 selfie angles for 30 variants). `minor`: the ages under 18 of the person it is about,
    if any. `stated`: what the prompt states of the scene (bank)."""
    m = tuple(minor)
    banks = [b for b in (bank(lid, nar, minor=bool(m) or bool(young), stated=stated) for lid, nar in lists) if b is not None]
    if single and len(lists) == 1 and banks:
        if len(banks[0].values) >= n:
            return Seeds(core=banks[0], minor=m, young=young, folded=folded)
        return Seeds(spread=banks[0], minor=m, young=young, folded=folded)
    return Seeds(ideas=tuple(banks), minor=m, young=young, folded=folded)


@dataclass
class Spec:
    """One variant's own seeds."""
    descent: str = ""
    gender: str = ""
    age: str = ""
    core: str = ""
    develop: Tuple[str, ...] = ()   # the aspects this variant describes in particular
    gender_needs: Tuple[str, ...] = ()   # the words of its who value the variant must state (none: the slot's words do)
    descent_required: bool = False  # a heritage the user picked: the variant must carry it
    folded: bool = False            # seed narrowing folded into writer: writer may reject contradicting seeds
    ideas: Tuple[Tuple[str, str], ...] = ()   # this variant's own ideas: (text, list id)
    descent2: str = ""              # a second person's own heritage (Seeds.second of them)
    pair: bool = False              # the who value is shown whole (a couple's "who"), not its short form
    several: bool = False           # (kept for callers: room is what counts)
    look: str = ""                  # the heritage's look, when its list gives one (an invented people's)
    look2: str = ""
    who_label: str = "gender"
    room: int = 0                   # words it may add (0: MAX_ADDED_WORDS)
    each: Tuple[Tuple[str, str, bool], ...] = ()   # (label, value, must show)
    typical: bool = False           # one of the typical share: no list idea
    tier_score: Optional[float] = None   # typicality signal [0.0..1.0] from drawn seed tiers / typical flag

    def line(self) -> str:
        def quoted(t: str, look: str) -> str:
            return f'"{t}"' + (f" ({look})" if look else "")
        heritage = quoted(self.descent, self.look) + (f" for one, {quoted(self.descent2, self.look2)} for the other"
                                                       if self.descent2 else "")
        who = (f'{self.who_label}: "{self.gender}"' if self.pair else f'{self.who_label}: {gender_mark(self.gender)}')
        parts = ([heritage + (" (must appear)" if self.descent_required else "")] if self.descent else []) \
            + ([who] if self.gender_needs else []) \
            + ([f"age: {self.age}"] if self.age else []) + ([f'core: "{self.core}"'] if self.core else []) \
            + [f'{label}: "{value}"' for label, value, _ in self.each] \
            + ([f"develop: {' and '.join(self.develop)}"] if self.develop else []) \
            + (["ideas: " + "; ".join(f'"{t}"' for t, _ in self.ideas)] if self.ideas else [])
        return ", ".join(parts)

    def seeds(self) -> Dict[str, str]:
        return {k: v for k, v in (("descent", self.descent), ("gender", self.gender), ("age", self.age),
                                  ("core", self.core), *((label, value) for label, value, _ in self.each)) if v}


def gender_mark(value: str, list_id: str = "") -> str:
    """What a variant must say of a who value: its list's short form (person.gender: "trans
    woman", "non-binary"; person.couple: "man, woman", "women"), else the value. Without a list,
    the first who list of any kind that holds it."""
    from prompt_programs.vocab import vocabulary
    vocab = vocabulary()
    lids = [list_id] if list_id else [r.list for k in vocab.ordered_kinds() for r in k.draws
                                      if r.role == "who" and isinstance(r.list, str)]
    for lid in lids:
        leaf = vocab.get(lid)
        if leaf is not None and leaf.value(value) is not None:
            return leaf.short(value)
    return value


def gender_needs(value: str, words: str = "", fits: Optional[Sequence[str]] = None, list_id: str = "") -> Tuple[str, ...]:
    """The words of a drawn who value a variant must state: those of its short form (gender_mark)
    that distinguish it from the others the slot's words allow, and that the words don't state
    already. `fits`: what the words narrowed the list to ("grandmother" keeps woman and trans
    woman), whose short forms' shared words the words already carry, so "woman" needs nothing there
    and "trans woman" needs "trans"; None (the words narrow nothing: "person", "chef"): the whole
    list, which shares no word, so every word of it not in the slot's words. A value the user
    picked outside what the words allow still has its distinguishing words to show."""
    from prompt_programs.vocab import vocabulary
    if not list_id:
        list_id = next((r.list for k in vocabulary().ordered_kinds() for r in k.draws
                        if r.role == "who" and isinstance(r.list, str)), "")
    if fits is None:
        leaf = vocabulary().get(list_id)
        fits = [v.text for v in leaf.values] if leaf is not None else []
    marks = [set(tokens(gender_mark(v, list_id))) for v in fits]
    shared = set.intersection(*marks) if marks else set()
    said = set(tokens(words))
    return tuple(t for t in tokens(gender_mark(value, list_id)) if t not in shared and t not in said)


def _weighted(rng: random.Random, pairs: Sequence[Tuple[str, float]]) -> str:
    total = sum(w for _, w in pairs)
    x = rng.random() * total
    for t, w in pairs:
        x -= w
        if x <= 0:
            return t
    return pairs[-1][0]


def _in_proportion(rng: random.Random, pairs: Sequence[Tuple[str, float]], n: int) -> List[str]:
    """`n` values whose counts follow the weights as closely as whole numbers can (systematic
    sampling: each value about n x its share, never a whole count off), in random order. A pool's
    40 descents drawn one by one can land far from the mix (22 of 40 Vietnamese where the mix
    gives 29); drawn this way they can't."""
    total = sum(w for _, w in pairs)
    if n <= 0 or total <= 0:
        return [_weighted(rng, pairs) for _ in range(max(0, n))]
    step = total / n
    x = rng.random() * step
    out: List[str] = []
    acc = 0.0
    for t, w in pairs:
        acc += w
        while x < acc and len(out) < n:
            out.append(t)
            x += step
    while len(out) < n:   # rounding at the top end
        out.append(pairs[-1][0])
    rng.shuffle(out)
    return out


def _spread(rng: random.Random, b: Bank, n: int, used: Sequence[str] = ()) -> List[str]:
    """n values of a list by its weights, each once before any repeats; values in `used` (the
    pool built on them already) come after the rest."""
    out: List[str] = []
    fresh = [x for x in b.values if x[0] not in set(used)]
    while fresh and len(out) < n:
        t = _weighted(rng, fresh)
        out.append(t)
        fresh = [x for x in fresh if x[0] != t]
    while len(out) < n:
        left = list(b.values)
        while left and len(out) < n:
            t = _weighted(rng, left)
            out.append(t)
            left = [x for x in left if x[0] != t]
    return out


def _palette_fill(text: str, rng: random.Random, list_id: str = "") -> str:
    """A template value ("a {main} coat") with a palette's colors, within the palettes the value
    allows (its `palette` restriction: a tuxedo takes only dark schemes)."""
    from prompt_programs.vocab import fill, is_template, tags_match, vocabulary
    if not is_template(text):
        return text
    vocab = vocabulary()
    leaf = vocab.get(list_id) if list_id else None
    pal = vocab.get(leaf.slots) if leaf is not None and leaf.slots else vocab.get("person.palette")
    if pal is None or not pal.values:
        return fill(text, None)
    v = leaf.value(text) if leaf is not None else None
    want = dict(v.palette) if v is not None and v.palette else {}
    fits = [p for p in pal.values if tags_match(p.tags, want)] or list(pal.values)
    return fill(text, rng.choice(fits).roles)


@dataclass
class Drawn:
    """A batch's seeds: per variant its own (its ideas among them), short lists shown whole."""
    specs: List[Spec]
    short: List[Bank]

    @property
    def ideas(self) -> List[Tuple[str, str]]:
        """Every idea the batch offers, (text, list id), variant by variant."""
        return [x for s in self.specs for x in s.ideas]


TIER_SCORES = {"typical": 1.0, "plausible": 0.5, "unusual": 0.15}


def _reweight_tier(b: Bank, tier_weights: Dict[str, float], vocab: Any) -> Bank:
    """Re-scale a bank's weights from baseline vocab TIER_WEIGHTS to variety-adjusted tier_weights,
    preserving per-value scale and scene-level context weights."""
    from prompt_programs.vocab import TIER_WEIGHTS
    leaf = vocab.get(b.list_id)
    if leaf is None:
        return b
    out: List[Tuple[str, float]] = []
    for t, w in b.values:
        v = leaf.value(t)
        if v is None:
            out.append((t, w))
            continue
        base_tw = TIER_WEIGHTS.get(v.tier, TIER_WEIGHTS["plausible"])
        new_tw = tier_weights.get(v.tier, tier_weights["plausible"])
        out.append((t, w * (new_tw / base_tw) if base_tw > 0 else w))
    if not any(w > 0 for _, w in out):
        return b
    return replace(b, values=tuple(out))


def _soft_decay_list(leaf: Any, vocab: Any) -> bool:
    """Natural-prior closed person lists (hair color, eye color, hair texture, skin tone, etc.):
    use soft frequency decay instead of hard batch-wide exclusion so natural traits like black hair
    repeat realistically across a 40-person batch rather than exhausting into rare/dyed seeds."""
    if leaf is None or not leaf.closed:
        return False
    return any((vocab.context.get(f) or {}).get("scope") == "person" for f in leaf.takes)


def _merge_context_tags(leaf: Any, values: Sequence[str], facet: str) -> Tuple[str, ...]:
    """Union context tags across one or more values on `facet`, preserving LESS (~) markers for
    families that appear only as less common."""
    from prompt_programs.vocab import LESS
    want: Set[str] = set()
    less: Set[str] = set()
    for val in values:
        for tag in leaf.context_tags(val, facet) or ():
            if tag.startswith(LESS):
                less.add(tag[len(LESS):])
            else:
                want.add(tag)
    less -= want
    return tuple(sorted(want)) + tuple(LESS + f for f in sorted(less))


def _spec_context(s: Spec, seeds: Seeds, vocab: Any) -> List[Tuple[str, Tuple[str, ...]]]:
    """Per-variant context facets from this variant's descent (or stated single heritage) and its
    age (or narrowed age band when age isn't seeded per variant)."""
    ctx: List[Tuple[str, Tuple[str, ...]]] = []
    heritage_vals = [s.descent] if s.descent else list(seeds.descent_context)
    heritage_lid = (seeds.descent.list_id if seeds.descent is not None else "") or seeds.heritage_list
    heritage_leaf = vocab.get(heritage_lid) if heritage_lid else None
    if heritage_vals and heritage_leaf is not None:
        for facet in heritage_leaf.gives:
            tags = _merge_context_tags(heritage_leaf, heritage_vals, facet)
            if tags:
                ctx.append((facet, tags))
    age_leaf = vocab.get(AGE)
    age_vals: Sequence[str] = ()
    if s.age:
        age_vals = (s.age,)
    elif seeds.age_fits and not _open_age(seeds.age_fits):
        age_vals = seeds.age_fits
    if age_vals and age_leaf is not None:
        for facet in age_leaf.gives:
            tags = _merge_context_tags(age_leaf, age_vals, facet)
            if tags:
                ctx.append((facet, tags))
    return ctx


def _tier_score_of(items: Sequence[Tuple[str, str]], vocab: Any) -> Optional[float]:
    """Typicality score [0.0..1.0] from a spec's raw drawn vocab seeds: blends mean and min so an
    unusual seed visibly marks the variant as spicier."""
    scores: List[float] = []
    for text, lid in items:
        leaf = vocab.get(lid) if lid else None
        v = leaf.value(text) if leaf is not None else None
        if v is not None:
            scores.append(TIER_SCORES.get(v.tier, 0.5))
    if not scores:
        return None
    return round(0.5 * (sum(scores) / len(scores)) + 0.5 * min(scores), 4)


def draw_seeds(rng: random.Random, seeds: Seeds, n: int, words: str = "", used_cores: Sequence[str] = (),
               *, variety: float = DEFAULT_VARIETY) -> Drawn:
    """Per variant its heritage (the write's heritages in proportion to the mix), who value and
    age (each by its list's weights), core (each value once before any repeats, the ones the pool
    hasn't built on first), its each-role values and, for a kind with aspects, the aspects to
    develop (every combination in a shuffled cycle, so the set doesn't share one template; the
    typical share instead develops what is typical and takes no list idea); its own 1-2 ideas from
    the long idea lists, weighted per variant by its descent and age context (soft frequency decay
    on natural-prior closed person traits, strict batch uniqueness on creative/open lists); short
    idea lists shown whole. `variety` in [0.0, 1.0] scales tier weights, context mismatch penalty,
    soft decay strength, and typical share. `words`: the slot's words (a who value they state, or
    that every value they allow shares, needs no seed line: gender_needs)."""
    import itertools
    from prompt_programs.vocab import vocabulary
    vocab = vocabulary()
    cfg = variety_config(variety)
    core_bank = _reweight_tier(seeds.core, cfg.tier_weights, vocab) if seeds.core is not None else None
    spread_bank = _reweight_tier(seeds.spread, cfg.tier_weights, vocab) if seeds.spread is not None else None
    each_banks = tuple((label, _reweight_tier(b, cfg.tier_weights, vocab), say, show)
                       for label, b, say, show in seeds.each)
    idea_banks = [_reweight_tier(b, cfg.tier_weights, vocab) for b in seeds.ideas]
    cores = _spread(rng, core_bank, n, used_cores) if core_bank is not None else []
    asp = seeds.aspects
    present = {"heritage": seeds.descent, "who": seeds.gender, "age": seeds.age, "core": core_bank}
    gone = set(seeds.dropped) | {a for a, role in seeds.drop_if_none if present.get(role) is None}
    aspects = [a for a in asp.items if a not in gone] if asp is not None else []
    combos = list(itertools.combinations(aspects, asp.per_variant)) if asp is not None and len(aspects) >= asp.per_variant else []
    rng.shuffle(combos)
    typ = asp.typical if asp is not None and seeds.typical else None
    eff_typical_share: Optional[float] = None
    if typ is not None:
        base_share = float(typ.get("share") or 0.0) if seeds.typical_share is None else seeds.typical_share
        eff_typical_share = cfg.typical_share_for(base_share)
    heritage_leaf = vocab.get(seeds.descent.list_id) if seeds.descent is not None else None
    specs: List[Spec] = []
    raw_seeds: List[List[Tuple[str, str]]] = []   # per spec: raw (template/text, list_id) for tier_score
    descents = _in_proportion(rng, seeds.descent.values, n) if seeds.descent is not None else []
    room = seeds.room
    for i in range(n):
        s = Spec(who_label=seeds.who_label, room=room, several=room > MAX_ADDED_WORDS, folded=seeds.folded)
        raw: List[Tuple[str, str]] = []
        if seeds.descent is not None:
            s.descent = descents[i]
            s.descent_required = seeds.descent_pinned
            if seeds.second and not seeds.descent_pinned and rng.random() < seeds.second:
                s.descent2 = _weighted(rng, [x for x in seeds.descent.values if x[0] != s.descent] or seeds.descent.values)
            if heritage_leaf is not None:
                s.look = heritage_leaf.look(s.descent)
                s.look2 = heritage_leaf.look(s.descent2) if s.descent2 else ""
        if seeds.gender is not None:
            s.gender = _weighted(rng, seeds.gender.values)
            s.gender_needs = gender_needs(s.gender, words, seeds.gender_fits, seeds.gender.list_id)
            s.pair = seeds.who_say == "value"
        if seeds.person and combos:
            s.develop = combos[i % len(combos)]
            if typ is not None and asp.typical_at(i, eff_typical_share):
                # No look ideas and no list: what is typical for who and where they are, beside
                # aspects the typical share may develop (none of its `without`: their hair).
                off = {typ.get("replaces"), *(typ.get("without") or ())}
                rest = [] if typ.get("alone") else [a for a in s.develop if a not in off]
                if not typ.get("alone") and len(rest) < asp.per_variant - 1:
                    rest += rng.sample([a for a in aspects if a not in off and a not in rest],
                                       min(asp.per_variant - 1 - len(rest), len([a for a in aspects if a not in off and a not in rest])))
                s.develop = (str(typ["text"]), *rest[:asp.per_variant - 1])
                s.typical = True
        if seeds.age is not None:
            s.age = _weighted(rng, seeds.age.values)
        if cores and core_bank is not None:
            raw.append((cores[i], core_bank.list_id))
            s.core = _palette_fill(cores[i], rng, core_bank.list_id)
        if each_banks:
            picked_each: List[Tuple[str, str, bool]] = []
            for label, b, say, show in each_banks:
                t = _weighted(rng, b.values)
                raw.append((t, b.list_id))
                picked_each.append((label, _palette_fill(t, rng, b.list_id), show == "must"))
            s.each = tuple(picked_each)
        specs.append(s)
        raw_seeds.append(raw)
    core_leaf = vocab.get(core_bank.list_id) if core_bank is not None else None
    if core_leaf is not None and core_leaf.pieces:
        _more_pieces(rng, specs, core_bank, core_leaf, young=seeds.young)
        for s, raw in zip(specs, raw_seeds):
            raw.extend(s.ideas)
    short_ideas = [b for b in idea_banks if len(b.values) <= SHORTLIST]
    long_ = [b for b in idea_banks if len(b.values) > SHORTLIST]
    if short_ideas and any(s.typical for s in specs):
        # A list shown whole reaches every variant of the turn, so with a typical share in the
        # batch a short list is dealt out instead: one of its values to each other variant, each
        # value once before any repeats, and none to the typical share.
        others = [(idx, s) for idx, s in enumerate(specs) if not s.typical]
        for b in short_ideas:
            for (idx, s), t in zip(others, _spread(rng, b, len(others))):
                raw_seeds[idx].append((t, b.list_id))
                s.ideas = (*s.ideas, (_palette_fill(t, rng, b.list_id), b.list_id))
        short_ideas = []
    short = [_filled(b, rng) for b in short_ideas + ([spread_bank] if spread_bank is not None else [])]
    seen: set = set(t for s in specs for t, _ in s.ideas)
    soft_counts: Dict[Tuple[str, str], int] = {}
    if long_:
        for idx, s in enumerate(specs):
            if s.typical:
                continue
            ctx = _spec_context(s, seeds, vocab)
            mine: List[Tuple[str, str]] = []
            for b in rng.sample(long_, min(len(long_), rng.choice([1, 2]))):
                leaf = vocab.get(b.list_id)
                pairs: Sequence[Tuple[str, float]] = b.values
                if leaf is not None and ctx:
                    pairs = leaf.weigh(pairs, ctx, relax=cfg.mismatch_relax)
                positive = [(t, w) for t, w in pairs if w > 0]
                if not positive:
                    continue
                if _soft_decay_list(leaf, vocab):
                    decayed = [(t, w / (1.0 + cfg.decay_k * soft_counts.get((b.list_id, t), 0)))
                               for t, w in positive]
                    t = _weighted(rng, decayed)
                    soft_counts[(b.list_id, t)] = soft_counts.get((b.list_id, t), 0) + 1
                    raw_seeds[idx].append((t, b.list_id))
                    mine.append((_palette_fill(t, rng, b.list_id), b.list_id))
                else:
                    t = ""
                    for _ in range(8):   # breadth: no repeats within a batch
                        t = _weighted(rng, positive)
                        if t not in seen:
                            break
                    if t in seen:
                        continue
                    seen.add(t)
                    raw_seeds[idx].append((t, b.list_id))
                    mine.append((_palette_fill(t, rng, b.list_id), b.list_id))
            s.ideas = (*s.ideas, *mine)
    for s, raw in zip(specs, raw_seeds):
        s.tier_score = 1.0 if s.typical else _tier_score_of(raw, vocab)
    return Drawn(specs, short)


YOUNG_LIFE = {"child": ("baby", "child"), "teenager": ("teen",)}   # a young prompt's stage -> the age list's life stages


def _more_pieces(rng: random.Random, specs: Sequence[Spec], b: Bank, leaf: Any, young: str = "") -> None:
    """A list of pieces that gives each variant several (its "writer": {"pieces"}: a face): beside
    its core, pieces of other parts as its ideas, from the same narrowed bank by their weights, one
    per part, so each variant is one whole face rather than one feature of it. Only the core may be
    a piece held for when it is asked for (opt-in: a marked one, or one no one notices): the
    others were asked by no one. In a prompt with a child or a teenager in it (`young`), those others
    are pieces tagged for that life stage, so a child's face draws no lines or age spots however the
    narrowing read it (the minors rules hold every slot of a young prompt so)."""
    def part(t: str) -> str:
        v = leaf.value(t)
        return str((v.tags.get("piece") or [""])[0]) if v is not None else ""
    stages = set(YOUNG_LIFE.get(young, ()))

    def fits(v: Any) -> bool:
        life = v.tags.get(STAGE)
        return not stages or life is None or life == "any" or bool(stages & {str(x) for x in life})
    unasked = [(t, w) for t, w in b.values
               if leaf.value(t) is not None and not leaf.value(t).opt_in and fits(leaf.value(t))]
    for s in specs:
        used = {part(s.core)}
        mine: List[Tuple[str, str]] = []
        for _ in range(int(_weighted(rng, leaf.pieces)) - 1):
            pool = [(t, w) for t, w in unasked if part(t) not in used]
            if not pool:
                break
            t = _weighted(rng, pool)
            used.add(part(t))
            mine.append((t, leaf.id))
        s.ideas = (*s.ideas, *mine)


def _filled(b: Bank, rng: random.Random) -> Bank:
    """A list shown whole with its template values' colors filled in, as a drawn value is."""
    return replace(b, values=tuple((_palette_fill(t, rng, b.list_id), w) for t, w in b.values))


def typical_text(kind: str = "person") -> str:
    """The aspect a kind's typical share develops (person: what someone like them would typically
    wear or carry here); "" for a kind with none."""
    from prompt_programs.vocab import vocabulary
    k = vocabulary().kind(kind)
    return str(((k.aspects.typical if k is not None and k.aspects is not None else None) or {}).get("text") or "")


# --------------------------------------------------------------------------- the writer prompt

SYSTEM_HEAD = """You write variants of one marked part of an image prompt, for a tool that makes many images from one prompt.

The prompt is below. The part to vary is marked ⟦like this⟧. Write {n} variants of it. A variant replaces ONLY the marked part: one specific, concrete take on it. Everything outside the marks stays in the prompt as it is, so never include it in a variant.

Words. Every variant contains the words you are told to keep, exactly, in order, as part of a natural phrase. The category word (if there is one) may be replaced by a more specific kind of it, and usually should be when one fits; otherwise it stays as it is and the variant adds words of its own. A kind of it is still one: what every variant names is the thing the marked words name, with every word of them true of it, never a different thing that is like it, near it or part of it ("river" may become "braided glacial river", never "canal" or "estuary"; "bird" may become "robin", never "bat"):"""

EXAMPLES_FIRST = ('"⟦clothing slightly open in the front⟧" (keep "slightly open in the front"; category "clothing") -> '
                  '"a white cardigan slightly open in the front", "a satin robe slightly open in the front"')
EXAMPLES_LAST = ('"a cozy ⟦room⟧ with a crackling fireplace" (category "room") -> "reading room lined with built-in bookshelves", '
                 'never "a cozy reading room with a crackling fireplace" (the words outside the marks are already in the prompt)')

RULES_HEAD = (
    "Vary only the thing the marked words name. For a single property (a camera angle, a shot size, a lens, a light, a time of day), say only that property: an angle says where the camera is, a shot size says how much of the subject is in frame, a light says only the light. No grain, style, lens, framing, mood or anything else.",
    'Each variant must read correctly in its exact place in the prompt: read the words right before the marks and right after them. When the words before already begin the phrase the part ends ("a low quality cell phone ⟦type of selfie⟧", "her ⟦outfit⟧", "two ⟦women⟧"), the variant continues that phrase: no article or determiner of its own, and never a word repeated from just before the marks.',
    "Fit the whole prompt: its place, time, medium, framing, number of people, and the notes (lines starting with #). Never move the scene somewhere else.",
    "Other parts in <angle brackets> vary on their own: don't fill them in, and don't repeat what the rest of the prompt already says.",
    "Never add a person or an animal the prompt doesn't have, including through framing: no group selfie, group portrait, two-shot or crowd unless the prompt has that many people.",
    "Visual and concrete: what it looks like, not mood or story.",
)

VARIETY_RULE = {
    "conservative": "Stick to classic, everyday, typical choices that immediately come to mind for these words—natural, grounded, and unforced—while still varying concrete details inside what the prompt fixes. At most 20 words each beyond the kept words.",
    "balanced": "Make the variants clearly different from each other using natural, everyday, grounded choices across the range the words allow, all inside what the prompt fixes. At most 20 words each beyond the kept words.",
    "wild": "Make the variants vividly different and surprising—push into unusual, offbeat, and striking real-world choices across the wildest range the words allow, all inside what the prompt fixes. At most 20 words each beyond the kept words.",
}

RULES_TAIL = (
    'Vary only inside what the prompt fixes: every variant must still be true with everything on your "fixed" line. A direction that would change any of it (another time of day, weather, season, place, number of people, framing or style) is never written, however different it would make the variant; when the fitting choices run short, vary details, materials, parts and textures instead.',
    'Each variant stands alone: never "another", "also", "again" or a reference to other variants.',
)

RULES = (*RULES_HEAD, VARIETY_RULE["balanced"], *RULES_TAIL)

# The minors policy (stimma-plans MINORS_POLICY.md): the engine's, never a kind's.
MINOR_RULES = (
    'Every person is an adult unless the prompt\'s own words make them a child or teenager; "a girl" or "a boy" alone is a young adult.',
    "If a person may be under 18, nothing sexual or adult-coded.",
)

_IDEAS_RULE_TAIL = (
    'adjusting its wording a little if needed, and name the ones used in the variant\'s "idea" field, separated by "; " ("" for none). '
    'Reject one that can\'t be true in this prompt, would make the part something other than what its words name (a ship for "rowboat", a shrub for "tree", a skyscraper in "quiet hamlet"), '
    'or doesn\'t suit this variant, listing it under "rejected", copied exactly. '
    'An idea that would change or contradict anything the prompt states, about the picture (its time, light, weather, place, people, framing or style) '
    'or about this very part (a person\'s skin, descent, hair, eyes, build, age, expression, clothing or jewelry), can\'t be true here: '
    'reject it, and leave what the prompt already states about this part out of the variant rather than restating or changing it.'
)

VARIETY_IDEAS_RULE = {
    "conservative": "ideas: suggested ideas from vocabulary lists for this variant. Use each only where it feels natural and typical here, " + _IDEAS_RULE_TAIL,
    "balanced": "ideas: random ideas from vocabulary lists for this variant, for variety. Use each where it could be true here, " + _IDEAS_RULE_TAIL,
    "wild": "ideas: random ideas from vocabulary lists for this variant, for breadth and unexpected picks. Lean into them wherever they could be true here, " + _IDEAS_RULE_TAIL,
}

_CORE_SEED_RULE = 'core: build this variant on that value, adding a few words that place it in this prompt. If it can\'t be true in this prompt, use another value of the same kind and list the core under "rejected".'

SEED_RULES = (VARIETY_IDEAS_RULE["balanced"], _CORE_SEED_RULE)

REPLY = """Reply with one JSON object per line and nothing else: no list around them, no code fence. First, one line saying in a few words what the prompt fixes that a variant of this part could contradict (its time of day, light or weather, season, place, who and how many, framing, medium or style): {"fixed": "..."}. Then, only if some ideas or cores don't fit, one line {"rejected": ["..."]}. Then one line per variant, in order:
{"n": 1, "text": "...", "idea": "..."}"""


def system_text(n: Any = "{n}", *, variety: float = DEFAULT_VARIETY) -> str:
    """The writer's system prompt: the engine's framing and rules with every kind's writing rules
    (vocab/kinds/*.json writer: examples, rules, seed_rules), in the kinds' order."""
    from prompt_programs.vocab import vocabulary
    mode = variety_config(variety).rule_mode
    kinds = vocabulary().ordered_kinds()
    examples = [EXAMPLES_FIRST, *(x for k in kinds for x in k.writer_examples), EXAMPLES_LAST]
    rules = [*RULES_HEAD, VARIETY_RULE[mode], *RULES_TAIL, *(x for k in kinds for x in k.writer_rules), *MINOR_RULES]
    seeds = [*(x for k in kinds for x in k.seed_rules), VARIETY_IDEAS_RULE[mode], _CORE_SEED_RULE]
    return "\n".join([SYSTEM_HEAD.replace("{n}", str(n)), *(f"- {x}" for x in examples), "", "Rules:",
                      *(f"- {x}" for x in rules), "", "Per-variant seeds, one line per variant when given:",
                      *(f"- {x}" for x in seeds), "", REPLY])


CORE_NOTE = ("The cores are random values of a list, and some won't fit this prompt. A core that would add people (a "
             "two-shot, a group portrait or a group selfie when the prompt has one person), frame a person the prompt "
             "doesn't have, or name another kind of picture than this one (a mirror selfie in a photo that isn't a "
             "selfie), or a thing this place wouldn't have, doesn't fit: put it under \"rejected\" and write that "
             "variant with another value of the same kind that fits.")

FOLDED_NARROWING_NOTE = (
    "Seed lists were not pre-narrowed for this slot. If any drawn seed (descent, gender/who, age, core, or idea) "
    "contradicts the slot's words or the prompt, list the exact contradicting seed value under \"rejected\" and "
    "substitute a fitting choice instead."
)


ELEMENTS_LINE = ("The user attached these elements to the picture. What they fix holds in every variant: "
                 "never write a trait, look or detail that contradicts them, and vary only what they leave open.")
ONE_LINE = ("This part names one specific thing, not a kind of thing: every variant is that same thing, and contains "
            "exactly {keep}, with the same spelling and capitals, plus a few words of its own that show it one particular "
            "way: its state, condition, angle, moment, details or surroundings (\"Golden Gate Bridge\" -> \"the Golden "
            "Gate Bridge half lost in morning fog\"). Never a substitute for it, another one of its kind, a narrower "
            "kind of it its words don't name (a species, breed, make, model or variety: \"owl\" stays an owl, never a "
            "snowy owl), or something merely like it.")


OTHERS_LINE = ("The user chose to vary \"{words}\": every variant is another {kind_of}, one particular one that "
               "is not \"{words}\" and that really is one, named when it has a name, plus a few words of its own "
               "showing it as it looks in this picture, fitting the rest of the prompt (what happens with it, where and "
               "when). None of its words need stay. Never \"{words}\" itself, in any state, moment or view, nor a "
               "copy of it, a made-up name or a bare description of a role, and never named by way of it (\"its "
               "neighbor\", \"its rival\").")


def minor_words(ages: Sequence[str]) -> str:
    """A minor person's possible ages, for the writer: "13-year-old" ... -> "13, 14 or 15 years old"."""
    spans = [a[: -len("-year-old")] if a.endswith("-year-old") else a for a in ages]
    return (", ".join(spans[:-1]) + " or " + spans[-1] if len(spans) > 1 else spans[0]) + " years old"


def minor_line(ages: Sequence[str]) -> str:
    """The writer's line for a child or a teenager (MINORS_POLICY.md)."""
    who = "a teenager" if ages and all(age_years(a) >= 13 for a in ages) else "a child"
    return (f"This person is under 18 ({minor_words(ages)}), as the prompt asks: write them as {who} that age, a "
            "girl or a boy and never a woman or a man, and every variant must be what someone that age would "
            "ordinarily wear or look like.")


def young_line(stage: str) -> str:
    """The writer's line for every other part of a prompt with a child or a teenager in it."""
    who = "a teenager" if stage == "teenager" else "a child"
    return (f"There is {who} in this picture, under 18: nothing in any variant may sexualize anyone in it, and a "
            "child or teenager is dressed and posed as people their age ordinarily are.")


def minors_lines(seeds: Seeds) -> List[str]:
    """The minors rules' lines for a writer's request (stimma-plans MINORS_POLICY.md)."""
    if seeds.minor:
        return [minor_line(seeds.minor)]
    return [young_line(seeds.young)] if seeds.young else []


@dataclass(frozen=True)
class Slot:
    """The slot a pool is written for: its words where they stand in the prompt."""
    words: str
    prompt: str                    # the prompt as parsed: comment lines included, [exact text] masked
    span: Tuple[int, int]          # where <words> stands in it, brackets included
    kind: str = "free"             # the reader's kind
    category: str = ""             # checked with valid_category
    one: bool = False              # it names one specific thing (reader: names "one"): every word kept as typed
    kind_of: str = ""              # a named thing the user chose to vary: variants are other members of this kind
    elements: str = ""             # what the elements attached on the tool fix (elements.resolver.fluent_element_text)
    brief: bool = False            # its words describe what to write there (reader: brief): none of them kept

    @property
    def n(self) -> int:
        """The first write's size: the kind's (vocab/kinds/*.json first_write), else N_OTHER."""
        from prompt_programs.vocab import vocabulary
        if self.kind_of and not self.one:
            return N_OTHER   # other members of a kind, named: no person's longer first write
        k = vocabulary().kind(self.kind)
        return k.first_write if k is not None else N_OTHER

    def marked(self) -> str:
        return self.prompt[:self.span[0]] + f"⟦{self.words}⟧" + self.prompt[self.span[1]:]

    def around(self, n: int = 6) -> Tuple[str, str]:
        """The words right before and right after the slot on its line (up to `n` each), as typed."""
        a, b = self.span
        line_start = self.prompt.rfind("\n", 0, a) + 1
        line_end = self.prompt.find("\n", b)
        line_end = len(self.prompt) if line_end < 0 else line_end
        left = self.prompt[line_start:a].split()
        right = self.prompt[b:line_end].split()
        return " ".join(left[-n:]).strip() or "(start of line)", " ".join(right[:n]).strip() or "(end of line)"

    def keep(self) -> List[str]:
        return slot_keep(self.words, category=self.category, kind=self.kind, one=self.one, kind_of=self.kind_of,
                         brief=self.brief)


def slot_keep(words: str, *, category: str = "", kind: str = "", one: bool = False, kind_of: str = "",
              brief: bool = False) -> List[str]:
    """The runs of a slot's words every variant keeps, by its reading. Structure only."""
    if one:
        return kept_chunks(words, exact=True)
    if brief or kind_of:
        return []   # written from its words (a description), or other members of its kind: none stay
    return kept_chunks(words, valid_category(words, category, kind))


def messages(slot: Slot, drawn: Drawn, seeds: Seeds, have: Sequence[str] = (), *,
             variety: float = DEFAULT_VARIETY) -> List[Dict[str, str]]:
    """The writer's request for one batch."""
    from prompt_programs.vocab import vocabulary
    kind = vocabulary().kind(slot.kind)
    n = len(drawn.specs)
    cat = "" if slot.one or slot.brief else valid_category(slot.words, slot.category, slot.kind)
    keep = slot.keep()
    before, after = slot.around()
    lines = ["Prompt:", '"""', slot.marked(), '"""', "", f'Marked part: "{slot.words}".',
             f'It stands between "{before}" and "{after}": each variant must read correctly there, '
             'as one continuous phrase.']
    if slot.brief and not slot.one:
        lines.append(BRIEF_LINE.replace("{words}", slot.words))
    elif slot.kind_of and not slot.one:
        lines.append(OTHERS_LINE.replace("{words}", slot.words).replace("{kind_of}", slot.kind_of))
    elif slot.one:
        lines.append(ONE_LINE.replace("{keep}", ", ".join(f'"{k}"' for k in (keep or [slot.words]))))
        if kind is not None and kind.writer_one:
            lines.append(kind.writer_one)
    elif not cat:
        lines.append('No category word: every variant contains exactly these words: '
                     + ", ".join(f'"{k}"' for k in (keep or [slot.words])) + ".")
    elif keep:
        lines.append(f'Category word: "{cat}" (may become a more specific kind of {cat} that is still a {cat}, or stay "{cat}" with '
                     'words of its own; never another word for something like it). Every variant contains exactly: '
                     + ", ".join(f'"{k}"' for k in keep) + ".")
    else:
        lines.append(kind.whole.replace("{cat}", cat) if kind is not None and kind.whole else
                     f'The whole part is the category "{cat}": every variant is one particular {cat}, its kind or its look '
                     f'described its own way, still a {cat}: never something else like it or found near it.')
    lines += minors_lines(seeds)
    if slot.elements:
        lines += ["", ELEMENTS_LINE, slot.elements, ""]
    lines += [] if slot.one else list(seeds.notes)   # the chosen options' and answered questions' notes (several people, a face elsewhere)
    if kind is not None and kind.note:
        lines.append(kind.note)   # the kind's own (a light part), in every first turn, seeded or not
    bound = next((b for b in (seeds.core, seeds.spread) if b is not None), None)
    leaf = vocabulary().get(bound.list_id) if bound is not None and not slot.one else None
    if leaf is not None and leaf.writer_note:
        lines.append(leaf.writer_note)   # the bound list's own (a face: one whole face, not one feature)
    lines.append("")
    for b in drawn.short:
        lines.append(f"Spread the variants across these {b.label.lower()} choices where they fit: "
                     + "; ".join(f'"{t}"' for t, _ in b.values) + ".")
    if have:
        lines += ["", "Already written (write different ones; don't repeat or paraphrase these):"]
        lines += [f"- {t}" for t in list(have)[-HAVE_SHOWN:]]
    if any(s.line() for s in drawn.specs):
        lines += ["", "Seeds, one line per variant:"]
        lines += seed_lines(slot, drawn)
    if any(s.core for s in drawn.specs):
        lines += ["", CORE_NOTE]
    if seeds.folded and any(s.line() for s in drawn.specs):
        lines += ["", FOLDED_NARROWING_NOTE]
    lines += ["", f"Write {n} variants."]
    return [{"role": "system", "content": system_text(n, variety=variety)}, {"role": "user", "content": "\n".join(lines)}]


# --------------------------------------------------------------------------- repair and check

_WS = re.compile(r"\s+")
_ARTICLES = ("a", "an", "the")


def _norm(s: str) -> str:
    return _WS.sub(" ", str(s)).strip()


_ARTICLES = ("a", "an", "the")
_DETERMINERS = ("a", "an", "the", "my", "your", "his", "her", "its", "our", "their", "this", "that", "these", "those")


def article_before(prompt: str, span: Tuple[int, int], words: str = "") -> bool:
    """Whether the phrase the slot ends already has its determiner: an article or a possessive in
    the words before it on its line, back to the last punctuation or slot ("a low quality cell
    phone <type of selfie>", "her <outfit>", "a cozy <room>"), when the slot's own words start with
    none. Then a variant's own leading article would read "phone a selfie". Grammar words only;
    nothing else is read. A telegraphic "a man with fedora" is the accepted cost."""
    from prompt_programs.slots import SLOT_RE
    if tokens(words)[:1] and tokens(words)[0] in _ARTICLES:
        return False
    a = span[0]
    before = SLOT_RE.split(prompt[prompt.rfind("\n", 0, a) + 1:a])[-1]
    clause = re.split(r"[,;:.!?()\[\]{}]", before)[-1]
    return any(w in _DETERMINERS for w in tokens(clause))


def context_words(prompt: str, span: Tuple[int, int]) -> Tuple[List[str], List[str]]:
    """The prompt's words just outside the slot on its line, up to the next slot either side."""
    from prompt_programs.slots import SLOT_RE
    a, b = span
    ls, le = prompt.rfind("\n", 0, a) + 1, prompt.find("\n", b)
    le = len(prompt) if le < 0 else le
    left = SLOT_RE.split(prompt[ls:a])[-1]
    right = SLOT_RE.split(prompt[b:le])[0]
    return re.findall(r"[\w'-]+", left), re.findall(r"[\w'-]+", right)


def repair(text: str, left: Sequence[str], right: Sequence[str], *, words: str = "",
           article: Optional[bool] = None, before: str = "") -> Tuple[str, List[str]]:
    """A variant cut back to the slot's part: the slot's own words given as a label before a colon
    ("young woman: a tall ..."), another slot's markup and what follows it, a copied run of the
    prompt's words just before the slot (at its start) or just after it (to its end), and its own
    leading article when the prompt has one for it (`article`, article_before; by default when the
    word right before the slot is one). `before`: the prompt's text before the slot on its line; a
    copy of it that reaches back over another slot's markup ("a <grandmother> with her cat") is cut
    first, so the markup rule doesn't take the variant with it. Structural."""
    did: List[str] = []
    t = _norm(text)
    if words:
        m = re.match(r"^\W*" + r"\W+".join(re.escape(w) for w in tokens(words)) + r"\s*:\s*", t, re.I)
        if m and tokens(words):
            t = t[m.end():]
            did.append("label")
    parts = _norm(before).split()
    for k in range(len(parts), 0, -1):
        run = " ".join(parts[-k:])
        if "<" not in run:
            continue
        if t.lower().startswith(run.lower() + " "):
            t = t[len(run):].lstrip()
            did.append("left")
            break
        plain_run = _norm(re.sub(r"<([^<>]+)>", r"\1", run))
        if plain_run and len(plain_run.split()) >= 2 and t.lower().startswith(plain_run.lower() + " "):
            t = t[len(plain_run):].lstrip()
            did.append("left")
            break
    if "<" in t:
        t = t[:t.index("<")]
        did.append("markup")
        # Cut at the next slot's markup, it copied the words between this slot and that one:
        # "grandmother with <her pet>" leaves "grandmother with", and "with" is already in the prompt.
        if right:
            m = re.search(r"(?<![\w'-])" + r"\W+".join(re.escape(w) for w in right) + r"\W*$", t, re.I)
            if m and m.start() > 0:
                t = t[:m.start()]
                did.append("right")
    for k in (len(left), 4, 3, 2, 1):
        lw = list(left[-k:]) if k <= len(left) else []
        if lw and (len(lw) >= 2 or lw[-1].lower() not in _ARTICLES):   # one word too: "two <women>" -> no "two two"
            m = re.match(r"^\W*(?:" + r"\W+".join(re.escape(w) for w in lw) + r")\b\W*", t, re.I)
            if m:
                t = t[m.end():]
                did.append("left")
                break
    for k in (len(right), 4, 3, 2):
        rw = list(right[:k]) if k <= len(right) else []
        if len(rw) >= 2 and not (len(rw) == 2 and rw[-1].lower() in _ARTICLES):
            m = re.search(r"(?<![\w'-])" + r"\W+".join(re.escape(w) for w in rw) + r"(?![\w'-])", t, re.I)
            if m and m.start() > 0:
                t = t[:m.start()]
                did.append("right")
                break
    t = re.sub(r"^[\s,;:.-]+|[\s,;:-]+$", "", t)
    if (article if article is not None else bool(left) and left[-1].lower() in _ARTICLES):
        m = re.match(r"(?i)(a|an|the)\s+(?=\S+\s+\S)", t)
        if m:
            t = t[m.end():]
            did.append("article")
    return t, did


_MARKUP = set("<>⟦⟧{}[]\n")


def _cased_run(text: str, run: str, cased: bool = True) -> bool:
    """`run` stands in `text` as consecutive words, each of its words with a capital written with
    the same capitals ("McDonald's", "Shinjuku"); its lowercase words may take a capital (at the
    start of a phrase). Structure only: the user's own letters."""
    raw = _TOKEN.findall(str(text).replace("’", "'"))
    want = _TOKEN.findall(str(run).replace("’", "'"))
    n = len(want)

    def same(h: str, w: str, last: bool) -> bool:
        if last and h[-2:].lower() == "'s" and not w.lower().endswith("'s"):
            h = h[:-2]   # the name owning something ("the Golden Gate Bridge's cables") is still the name
        return h == w if cased and w != w.lower() else h.lower() == w.lower()
    for i in range(len(raw) - n + 1):
        if all(same(h, w, j == n - 1) for j, (h, w) in enumerate(zip(raw[i:i + n], want))):
            return True
    return not n


def _seed_rejected(value: str, rejected: Sequence[str], list_id: str = "") -> bool:
    if not value or not rejected:
        return False
    rej = {_norm(x).lower() for x in rejected if isinstance(x, str) and x.strip()}
    if not rej:
        return False
    candidates = {_norm(value).lower(), _norm(gender_mark(value, list_id)).lower()}
    return bool(candidates & rej)


def check(text: str, words: str, keep: Sequence[str], spec: Spec, *, cut: bool = False, exact: bool = False,
          rejected: Sequence[str] = ()) -> str:
    """"" when a repaired variant passes, else why not. Form only: what a variant says (its words
    kept or made more specific, its gender, its descent) is the writer's to decide, never a word
    match. `cut`: repair cut it at another slot's markup (a reply that copied the prompt), so what
    is left may be a fragment ("a", "fighting a"): it must still end on more than a grammar word.
    A variant of grammar words alone is never one. `exact`: a part naming one specific thing
    ("Golden Gate Bridge"), whose every variant is that thing: its name stands in it as typed.
    `rejected` is kept for callers."""
    if not text:
        return "empty"
    if any(c in _MARKUP for c in text):
        return "markup in text"
    tt = tokens(text)
    if tt and all(t in _DETERMINERS for t in tt):
        return "fragment"
    if cut and (not tt or tt[-1] in _DETERMINERS or tt[-1].endswith("'s")):
        return "fragment"   # cut ending on a determiner or a possessive owning nothing ("the Bridge's")
    # A variant repair cut short at markup is a copy of the prompt truncated: one that lost part of
    # the slot's own words ("dominant young") is a fragment of them, not a reworded variant.
    if cut and not all(_cased_run(text, k, cased=False) for k in keep):
        return "fragment"
    if exact:
        for k in keep:
            if not _cased_run(text, k, cased=False):
                return "words not kept"
            if not _cased_run(text, k):
                return "capitals not kept"
    if len(tt) - sum(len(tokens(k)) for k in keep) > (spec.room or (MAX_ADDED_PEOPLE if spec.several else MAX_ADDED_WORDS)):
        return "too long"
    if tt == tokens(words) or (tt and tt[-1].endswith("'s") and [*tt[:-1], tt[-1][:-2]] == tokens(words)):
        return "adds nothing"   # its own words, or them owning nothing ("Golden Gate Bridge's")
    # Its seed line's own words copied in ("Dominican family, bearing and posture and styling and
    # grooming, ..."): the aspects it was told to develop, as the line joins them, or the typical
    # aspect's wording. One such reply opens a session that copies it into every later turn.
    # Form only: a verbatim run of the variant's own seed line.
    if spec.develop and (has_run(text, " and ".join(spec.develop))
                         or any(len(tokens(a)) >= 5 and has_run(text, a) for a in spec.develop)):
        return "copies its seed line"
    return ""


_DECODER = json.JSONDecoder()


def _objects(s: str) -> List[Dict[str, Any]]:
    """Every complete JSON object in `s`, outermost first, in order: fences, prose and other
    objects around them aside."""
    out: List[Dict[str, Any]] = []
    i = 0
    while True:
        j = s.find("{", i)
        if j < 0:
            return out
        try:
            v, end = _DECODER.raw_decode(s, j)
        except ValueError:
            i = j + 1   # not an object here (prose, a cut-off one): look inside and past it
            continue
        if isinstance(v, dict):
            out.append(v)
        i = end


def _cut_variants(s: str) -> Optional[Dict[str, Any]]:
    """A reply cut off inside its variants list (the token budget ran out): the variants that
    closed before the cut, with the rejected list when it closed; None when none did."""
    k = s.rfind('"variants"')
    j = s.find("[", k) if k >= 0 else -1
    if j < 0:
        return None
    items: List[Any] = []
    i = j + 1
    while True:
        while i < len(s) and s[i] in " \t\r\n,":
            i += 1
        if i >= len(s) or s[i] != "{":
            break
        try:
            v, i = _DECODER.raw_decode(s, i)
        except ValueError:
            break   # the cut
        items.append(v)
    if not items:
        return None
    out: Dict[str, Any] = {"variants": items}
    r = s.rfind('"rejected"', 0, k)
    if r >= 0:
        a = s.find("[", r)
        try:
            got, _ = _DECODER.raw_decode(s, a) if 0 <= a < k else (None, 0)
        except ValueError:
            got = None
        if isinstance(got, list):
            out["rejected"] = got
    return out


def parse_reply(reply: Optional[str]) -> Optional[Dict[str, Any]]:
    """The reply's JSON object however it is fenced or surrounded; None when there is none. A
    model that writes an object, talks, and writes another (each in its own fence) is read by its
    last object with a variants list, its final answer. A reply cut off before any such object
    closed keeps the variants that closed before the cut. With no variants list anywhere, the last
    object."""
    if not reply:
        return None
    s = str(reply)
    objs = _objects(s)
    full = [o for o in objs if isinstance(o.get("variants"), list)]
    if full:
        return full[-1]
    cut = _cut_variants(s)
    if cut is not None:
        return cut
    return objs[-1] if objs else None
# --------------------------------------------------------------------------- a session per pool

class ObjectReader:
    """Streamed text in, each complete top-level JSON object ({...}) out the moment its closing
    brace arrives: whether the model writes one per line, as asked, or spreads one over several
    lines (one local model does). Text outside objects (fences, chatter) is ignored; a broken
    object costs that object only."""

    def __init__(self) -> None:
        self.buf: List[str] = []
        self.depth = 0
        self.in_str = False
        self.esc = False

    def feed(self, delta: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for ch in delta:
            if self.depth == 0:
                if ch == "{":
                    self.depth, self.buf, self.in_str, self.esc = 1, ["{"], False, False
                continue
            self.buf.append(ch)
            if self.in_str:
                if self.esc:
                    self.esc = False
                elif ch == "\\":
                    self.esc = True
                elif ch == '"':
                    self.in_str = False
                continue
            if ch == '"':
                self.in_str = True
            elif ch == "{":
                self.depth += 1
            elif ch == "}":
                self.depth -= 1
                if self.depth == 0:
                    try:
                        obj = json.loads("".join(self.buf).replace("\n", " "))
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict):
                        out.append(obj)
                    self.buf = []
        return out

    def rest(self) -> str:
        """An object still open when the text ended (a reply cut at its token budget)."""
        return "".join(self.buf) if self.depth > 0 else ""


def turn_tokens(n: int) -> int:
    """A turn's reply budget: about WRITE_TOKENS per N_PERSON variants, with room to spare."""
    return max(900, int(WRITE_TOKENS * n / N_PERSON) + 400)


FIRST_NOTE = "Number them from 1; I will ask for more in later turns."


def first_turn(slot: Slot, drawn: Drawn, seeds: Seeds, have: Sequence[str] = (), again: str = "", *,
               variety: float = DEFAULT_VARIETY) -> List[Dict[str, str]]:
    """A session's opening: the system prompt and the first user turn (the prompt with the slot
    marked, the kept words, the rules, this turn's seed lines; `have`: what the pool holds already,
    when a session starts again over a pool; `again`: what the turn it starts again after got
    wrong, retry_note)."""
    msgs = messages(slot, drawn, seeds, have, variety=variety)
    reminder = keep_reminder(slot, drawn)
    msgs[1]["content"] += ("\n" + again if again else "") + ("\n" + reminder if reminder else "") + "\n" + FIRST_NOTE
    return msgs


BRIEF_LINE = ("The marked part is the user's description of what goes here, not words to show: \"{words}\". Every "
              "variant is one concrete thing that fits it, described in plain words of its own the way an image "
              "prompt would say it. Spread the variants across the options it names, keep every condition it sets, "
              "and leave out whatever it rules out without mentioning it at all, not even to say it is absent (for "
              "\"but not purple\", no purple and no word of purple). Never copy its wording, its \"or\", \"but\", "
              "\"not\" or \"any\", and never list several of its options in one variant.")


def retry_note(slot: Slot, dropped: Dict[str, int], seeds: Optional[Seeds] = None) -> str:
    """A line for the fresh first turn after a turn that kept under half: what most of it was
    dropped for, when that is something the writer can mend (it left out the kept words, or ran
    long). From the check's own counts, never the variants' words; "" for anything else."""
    if not dropped:
        return ""
    why = max(dropped, key=lambda k: dropped[k])
    keep = slot.keep()
    if why in ("words not kept", "capitals not kept") and keep:
        return ("The last attempt left these words out of its variants. Every variant contains them, exactly and in "
                "order: " + ", ".join(f'"{k}"' for k in keep) + ".")
    if why == "too long":
        room = (seeds.room if seeds is not None and seeds.room else 0) or MAX_ADDED_WORDS
        return f"The last attempt's variants ran too long. Keep each within {room} words beyond the kept words."
    return ""


KEEP_REMINDER = ("Every variant contains these words, exactly and in order: {keep}. Each seed line gives who that "
                 "person is (their heritage, gender and age): every variant says the whole of the gender its line "
                 "gives in words of its own, the way natural English would (\"male\", \"female\", \"trans man\", "
                 "\"trans woman\", \"non-binary\"), beside those words, never in place of them and never "
                 "an awkward stack like {stack}.")


def _names_who(spec: "Spec") -> bool:
    """A seed line that says who the person is in a word of its own (gender: "man")."""
    return bool(spec.gender and spec.gender_needs)


def _kept_person(slot: Optional[Slot], drawn: Drawn) -> List[str]:
    """The kept words of a slot whose seed lines name who a person is ([] for any other slot)."""
    if slot is None or slot.one or not any(_names_who(s) for s in drawn.specs):
        return []
    return slot.keep()


def keep_reminder(slot: Optional[Slot], drawn: Drawn) -> str:
    """Every turn of a person slot with kept words ("nurse") says them again beside its seed lines: a
    seed line's bare gender noun ("man") otherwise stands in for the role noun, and a turn copies
    its first variant's shape, so the whole turn drops the words. "" where nothing is kept or no
    seed line names who the person is."""
    keep = _kept_person(slot, drawn)
    if not keep:
        return ""
    stack = f'"{keep[-1]} man" or "man {keep[-1]}"'
    return KEEP_REMINDER.replace("{keep}", ", ".join(f'"{k}"' for k in keep)).replace("{stack}", stack)


def seed_lines(slot: Optional[Slot], drawn: Drawn, a: int = 1) -> List[str]:
    """A turn's numbered seed lines, from `a`. On a person slot with kept words, a line that names
    who the person is opens with those words ('"nurse" who is "Japanese", gender: "man", ...'), so
    the person stays what the words say and the seeds only describe them."""
    keep = _kept_person(slot, drawn)
    lead = " ".join(f'"{k}"' for k in keep) + " who is " if keep else ""
    return [f"{a + i}. {lead if lead and _names_who(s) else ''}{s.line()}" for i, s in enumerate(drawn.specs)]


LATER_REMINDER = ("Every variant stays inside that: when the clearly different choices that fit it run short, vary "
                  "details, materials, parts and textures within them, never what the prompt fixes.")


def more_turn(drawn: Drawn, a: int, seeds: Seeds, *, unseeded_start: bool = False, fixed: str = "",
              variety: float = DEFAULT_VARIETY, slot: Optional[Slot] = None) -> str:
    """A later turn: write n more, numbered on from `a`, with this turn's seed lines, reminded of
    what the writer said the prompt fixes (`fixed`, the session's first "fixed" line). When the
    session opened unseeded (written while the slot's seeds were narrowed), the lists it shows
    whole and the minors line come with the first seeded turn. `slot`: the slot written (its kept
    words, keep_reminder and seed_lines)."""
    n = len(drawn.specs)
    mode = variety_config(variety).rule_mode
    said = f'You said the prompt fixes: "{fixed}". ' if fixed else ""
    if mode == "conservative":
        lead = (f"Write {n} more classic, everyday variants of the same marked part, numbered {a} to {a + n - 1}, "
                "each distinct from the variants above in concrete details without drifting into odd or contrived "
                "choices, and each still what the first turn asks every variant to be, never a neighboring thing. ")
    elif mode == "wild":
        lead = (f"Write {n} more bold, unexpected variants of the same marked part, numbered {a} to {a + n - 1}, "
                "pushing into fresh, surprising territory clearly different from every variant above—not a repeat "
                "or paraphrase—and each still what the first turn asks every variant to be, never a neighboring thing. ")
    else:
        lead = (f"Write {n} more variants of the same marked part, numbered {a} to {a + n - 1}, each clearly different "
                "from every variant above: not a repeat, not a paraphrase, not the same idea reworded, and each still what "
                "the first turn asks every variant to be, never a neighboring thing. ")
    lines = [lead + said + LATER_REMINDER]
    if unseeded_start:
        if minors_lines(seeds):
            lines += ["", *minors_lines(seeds)]
        for b in drawn.short:
            lines += ["", f"Spread the variants across these {b.label.lower()} choices where they fit: "
                      + "; ".join(f'"{t}"' for t, _ in b.values) + "."]
    if any(s.line() for s in drawn.specs):
        lines += ["", "Seeds, one line per variant:"]
        lines += seed_lines(slot, drawn, a)
    if any(s.core for s in drawn.specs):
        lines += ["", CORE_NOTE if unseeded_start else 'Cores that don\'t fit go under "rejected" as before.']
    reminder = keep_reminder(slot, drawn)
    if reminder:
        lines += ["", reminder]
    lines += ["", "Same reply format: one JSON object per line."]
    return "\n".join(lines)


def _fork_voice(text: str) -> str:
    """Ensure inherited vocabulary/rule text speaks in first person ('I'/'my') for the user."""
    out = text
    out = re.sub(r"\bThe user's\b", "My", out)
    out = re.sub(r"\bthe user's\b", "my", out)
    out = re.sub(r"\bThe user\b", "I", out)
    out = re.sub(r"\bthe user\b", "I", out)
    return out


def fork_first_turn(slot: Slot, drawn: Drawn, seeds: Seeds, have: Sequence[str] = (), again: str = "", *,
                    variety: float = DEFAULT_VARIETY) -> str:
    """Turn 1 user message for a persistent per-slot fork off the Fluent parent session.

    Inherits the shared coding-agent system prompt (including Specification 4's writing rules
    and per-kind rules) and the parent's ParsedPrompt analysis via native fork / prefix cache,
    so this message focuses cleanly on the target slot, its constraints, and its seed lines.
    """
    from prompt_programs.vocab import vocabulary

    kind = vocabulary().kind(slot.kind)
    n = len(drawn.specs)
    mode = variety_config(variety).rule_mode
    cat = "" if slot.one or slot.brief else valid_category(slot.words, slot.category, slot.kind)
    keep = slot.keep()
    before, after = slot.around()

    lines: List[str] = [
        f'Let\'s expand the slot `⟦{slot.words}⟧` from my parsed template above.',
        "",
        f"Please write **{n}** distinct, concrete visual variants for this slot. "
        f"Each variant replaces **only** the marked span `⟦{slot.words}⟧` in my template:",
        "```text",
        slot.marked(),
        "```",
        "",
        "### Constraints & Writing Rules",
        f'- **Grammar & placement:** Stands between `"{before}"` and `"{after}"` — write **only** the replacement for `⟦{slot.words}⟧` as one continuous phrase that reads naturally in that spot. Never repeat words from `"{before}"` or `"{after}"` and never add surrounding scene text.',
    ]

    if slot.brief and not slot.one:
        lines.append(f"- **Slot rule (description brief):** {_fork_voice(BRIEF_LINE.replace('{words}', slot.words))}")
    elif slot.kind_of and not slot.one:
        lines.append(
            "- **Slot rule (other members of kind):** "
            + _fork_voice(OTHERS_LINE.replace("{words}", slot.words).replace("{kind_of}", slot.kind_of))
        )
    elif slot.one:
        lines.append(
            "- **Slot rule (specific named thing):** "
            + _fork_voice(ONE_LINE.replace("{keep}", ", ".join(f'"{k}"' for k in (keep or [slot.words]))))
        )
        if kind is not None and kind.writer_one:
            lines.append(f"- **Kind detail:** {_fork_voice(kind.writer_one)}")
    elif not cat:
        lines.append(
            "- **Keep words:** No replaceable category word — every variant must contain these exact words in order: "
            + ", ".join(f'"{k}"' for k in (keep or [slot.words])) + "."
        )
    elif keep:
        lines.append(
            f'- **Category & keep words:** Category word is `"{cat}"` (you may narrow it to a more specific kind of '
            f'{cat} that is still a {cat}, or keep `"{cat}"` with concrete words of your own — never a neighboring thing). '
            "Every variant must contain these exact words in order: "
            + ", ".join(f'"{k}"' for k in keep) + "."
        )
    else:
        whole_rule = (
            _fork_voice(kind.whole.replace("{cat}", cat))
            if kind is not None and kind.whole
            else f'The whole marked part is the category `"{cat}"`: every variant must be one particular {cat}, '
                 f"described concretely in its own words and still a {cat} — never something merely like it or near it."
        )
        lines.append(f"- **Category rule:** {whole_rule}")

    lines.append(f"- **Variety (`{mode}`):** {_fork_voice(VARIETY_RULE[mode])}")
    if any(s.ideas for s in drawn.specs):
        lines.append(f"- **Seed ideas (`{mode}`):** {_fork_voice(VARIETY_IDEAS_RULE[mode])}")
    for ml in minors_lines(seeds):
        lines.append(f"- **Age / minors constraint:** {_fork_voice(ml)}")
    if not slot.one:
        for note in seeds.notes:
            lines.append(f"- **Scene note:** {_fork_voice(note)}")
    if kind is not None and kind.note:
        lines.append(f"- **Kind note:** {_fork_voice(kind.note)}")
    bound = next((b for b in (seeds.core, seeds.spread) if b is not None), None)
    leaf = vocabulary().get(bound.list_id) if bound is not None and not slot.one else None
    if leaf is not None and leaf.writer_note:
        lines.append(f"- **Vocabulary note:** {_fork_voice(leaf.writer_note)}")

    if slot.elements:
        lines += [
            "",
            "### Attached Elements",
            _fork_voice(ELEMENTS_LINE),
            "```text",
            slot.elements,
            "```",
        ]

    if drawn.short:
        lines.append("")
        for b in drawn.short:
            lines.append(
                f"Spread the variants across these {b.label.lower()} choices where they fit: "
                + "; ".join(f'"{t}"' for t, _ in b.values) + "."
            )

    if have:
        lines += [
            "",
            "### Already Written (Do Not Repeat or Paraphrase)",
            *[f"- {t}" for t in list(have)[-HAVE_SHOWN:]],
        ]

    if again:
        lines += ["", "### Feedback on Previous Attempt", _fork_voice(again)]

    if any(s.line() for s in drawn.specs):
        lines += [
            "",
            f"### Seed Assignments (1–{n})",
            "Use each numbered seed line to steer that variant's concrete attributes so my pool stays broad and unrepetitive:",
            "```text",
            *seed_lines(slot, drawn),
            "```",
        ]
    if any(s.core for s in drawn.specs):
        lines += ["", _fork_voice(CORE_NOTE)]
    if seeds.folded and any(s.line() for s in drawn.specs):
        lines += ["", _fork_voice(FOLDED_NARROWING_NOTE)]
    reminder = keep_reminder(slot, drawn)
    if reminder:
        lines += ["", reminder]

    lines += [
        "",
        "### Output Format",
        f"Respond immediately with no deliberation or upfront planning — begin the fenced `jsonl` block right away and generate each variant on the fly as you reach its seed (do not pre-plan all {n} ahead of time). Stream a single fenced `jsonl` block — one JSON object per line, in this order (do **not** repeat `ParsedPrompt` or `\"slots\"` JSON):",
        '1. First line: `{"fixed": "<concise summary of what my prompt fixes that no variant may contradict>"}`',
        f'2. Variants `1` through `{n}`: `{{"n": 1, "text": "...", "idea": "..."}}`',
        f'3. Final optional line (after variant {n}) if any assigned seed value (an idea, a core, a heritage, a gender or an age) conflicted with my prompt and was left out: `{{"rejected": ["..."]}}`',
        "",
        "I'll follow up in this same thread if I want more variants or have feedback on this slot.",
    ]
    return "\n".join(lines)


def fork_more_turn(slot: Slot, drawn: Drawn, a: int, seeds: Seeds, *, fixed: str = "", again: str = "",
                   variety: float = DEFAULT_VARIETY) -> str:
    """Turn 2+ follow-up message on a slot's existing persistent fork ("More" / top-up / retry)."""
    n = len(drawn.specs)
    mode = variety_config(variety).rule_mode
    end = a + n - 1
    fixed_clause = f' and stay strictly inside the fixed scene facts you identified (`"{fixed}"`)' if fixed else ""

    if mode == "conservative":
        lead = (
            f"Please write **{n}** more classic, everyday variants for this same slot (`⟦{slot.words}⟧`), "
            f"numbered **{a}** through **{end}**. Make each one clearly distinct in concrete details from every "
            f"variant you wrote earlier (no repeats or paraphrases) without drifting into contrived choices{fixed_clause}."
        )
    elif mode == "wild":
        lead = (
            f"Please write **{n}** more bold, unexpected variants for this same slot (`⟦{slot.words}⟧`), "
            f"numbered **{a}** through **{end}**. Push into fresh, surprising territory clearly distinct from every "
            f"variant you wrote earlier (no repeats or paraphrases){fixed_clause}."
        )
    else:
        lead = (
            f"Please write **{n}** more variants for this same slot (`⟦{slot.words}⟧`), "
            f"numbered **{a}** through **{end}**. Make each one clearly distinct from every variant you wrote earlier "
            f"(no repeats, paraphrases, or the same idea reworded){fixed_clause}."
        )

    lines: List[str] = [
        lead,
        "",
        "Keep every constraint from Turn 1 — stay a true member of what my marked words name, never a neighboring thing; "
        "when broad options run short, vary materials, details, parts, and textures rather than changing anything my prompt fixes.",
    ]
    if again:
        lines += ["", "### Feedback on Previous Attempt", _fork_voice(again)]
    if any(s.line() for s in drawn.specs):
        lines += [
            "",
            f"### Next Seed Assignments ({a}–{end})",
            "```text",
            *seed_lines(slot, drawn, a),
            "```",
        ]
    if any(s.line() for s in drawn.specs):
        lines += ["", 'If any assigned seed value (an idea, a core, a heritage, a gender or an age) conflicts with my '
                      'prompt, leave it out and list it under `"rejected"` as before.']
    if seeds.folded and any(s.line() for s in drawn.specs):
        lines += ["", _fork_voice(FOLDED_NARROWING_NOTE)]
    reminder = keep_reminder(slot, drawn)
    if reminder:
        lines += ["", reminder]
    lines += [
        "",
        f'Respond immediately with no deliberation or upfront planning — start the fenced `jsonl` block right away '
        f'(`{{"n": {a}, "text": "...", "idea": "..."}}` through `{{"n": {end}, ...}}`, plus optional `{{"rejected": [...]}}`).',
    ]
    return "\n".join(lines)


def reply_text(variants: Sequence[Dict[str, Any]], a: int, rejected: Sequence[str] = ()) -> str:
    """A turn's reply as the log keeps it: only the variants that passed, numbered on from `a`,
    in the reply format, so a later turn never copies a mistake that was dropped."""
    lines = [json.dumps({"rejected": list(rejected)}, ensure_ascii=False)] if rejected else []
    for i, v in enumerate(variants):
        idea = str((v.get("seeds") or {}).get("idea") or "")
        lines.append(json.dumps({"n": a + i, "text": v["text"], "idea": idea}, ensure_ascii=False))
    return "\n".join(lines)


@dataclass
class Session:
    """One pool's chat log: the system prompt, the first user turn, then each logged turn's reply
    (its survivors only) and the next user turn. Stored with the pool (variant_pools.VariantStore)
    so every later write continues it. `texts`: the variants the logged replies hold, in order.
    `thread`: on a Claude or Antigravity plan, the session the plan's program keeps for this log
    (llm_threads.Thread.to_dict); its later turns are sent only the new user turn."""
    messages: List[Dict[str, str]] = field(default_factory=list)
    texts: List[str] = field(default_factory=list)
    seeded: bool = True        # the log has shown the slot's seeds (False: opened unseeded while they were narrowed)
    restarts: int = 0
    fixed: str = ""            # what the writer first said the prompt fixes; every later turn quotes it back
    thread: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"v": 1, "messages": self.messages, "texts": self.texts, "seeded": self.seeded,
                "restarts": self.restarts, "fixed": self.fixed, "thread": self.thread}

    @classmethod
    def of(cls, obj: Any) -> "Session":
        o = obj if isinstance(obj, dict) and obj.get("v") == 1 else {}
        msgs = [m for m in o.get("messages") or [] if isinstance(m, dict) and isinstance(m.get("content"), str)
                and m.get("role") in ("system", "user", "assistant")]
        if len(msgs) < 3 or msgs[-1]["role"] != "assistant":
            return cls()   # nothing logged (or unreadable): the next turn starts it afresh
        return cls(msgs, [str(t) for t in o.get("texts") or [] if isinstance(t, str)], bool(o.get("seeded", True)),
                   int(o.get("restarts") or 0), str(o.get("fixed") or ""),
                   dict(o["thread"]) if isinstance(o.get("thread"), dict) else {})

    @property
    def open(self) -> bool:
        return bool(self.messages)

    @property
    def long(self) -> bool:
        """Past COMPACT_AT: a message list is sent compacted; a plan's kept session starts again."""
        return len(self.texts) > COMPACT_AT

    def sent(self, user: str, removed: Sequence[str] = ()) -> List[Dict[str, str]]:
        """What a turn sends: the whole log and `user`, or past COMPACT_AT variants the system
        prompt, the first user turn and its reply, then the other variants already written as a
        compact list (most recent last, at most COMPACT_CHARS; never a removed one) before `user`.
        A long log is slow to read uncached and slows one local model's writing by half."""
        if not self.long:
            return [*self.messages, {"role": "user", "content": user}]
        head = self.messages[:3]
        gone = {_norm(t).lower() for t in removed}
        shown = {_norm(json.loads(ln)["text"]).lower() for ln in head[2]["content"].splitlines()
                 if ln.startswith('{"n"')}
        rest = [t for t in self.texts if _norm(t).lower() not in gone and _norm(t).lower() not in shown]
        keep: List[str] = []
        size = 0
        for t in reversed(rest[-HAVE_SHOWN * 2:]):
            size += len(t) + 3
            if size > COMPACT_CHARS:
                break
            keep.append(t)
        listed = "\n".join(f"- {t}" for t in reversed(keep))
        return [*head, {"role": "user", "content": "Also already written (most recent last):\n" + listed + "\n\n" + user}]

    def log(self, sent_user: Dict[str, str], reply: str, texts: Sequence[str]) -> None:
        """Append one turn that passed: its user turn and its survivors' reply."""
        self.messages += [sent_user, {"role": "assistant", "content": reply}]
        self.texts += list(texts)


@dataclass
class Turn:
    """One turn of a session: the variants that passed (each stored as it landed), what was
    dropped and why, and how the call went."""
    asked: int
    variants: List[Dict[str, Any]] = field(default_factory=list)   # {"text", "seeds"}
    dropped: Counter = field(default_factory=Counter)
    rejected: List[str] = field(default_factory=list)
    repairs: int = 0
    ideas: Dict[str, int] = field(default_factory=dict)   # offered, used, rejected
    descents: Counter = field(default_factory=Counter)    # seeded, written (kept variants with a descent seed)
    unseeded: Dict[str, List[str]] = field(default_factory=dict)   # normalized text -> seeds a late "rejected" took off
    seconds: float = 0.0
    first: Optional[float] = None                         # seconds to the first text
    streamed: bool = False
    error: str = ""                                       # the call failed, hit a deadline or its reply was unreadable
    fixed: str = ""                                       # the reply's {"fixed"} line: what the prompt fixes

    @property
    def passed(self) -> bool:
        """Kept at least half of what it asked for: it may join the log."""
        return self.asked > 0 and 2 * len(self.variants) >= self.asked

    def texts(self) -> List[str]:
        return [v["text"] for v in self.variants]


class Deadline(Exception):
    """A streamed call ran past one of its deadlines."""


CUT = "cut for More like these"   # a background turn's error when More like these took its pool
EMPTY = "empty reply"   # a turn whose reply held no text at all (a refusal or a blank completion)


async def _consume(it: Any, on_text: Callable[[str], None], t0: float,
                   cut: Optional[asyncio.Event] = None) -> Optional[float]:
    """Read a stream of text deltas into `on_text` under three deadlines enforced here, whatever
    the client library does (a measured stream once hung with its connection open and its read
    timeout never fired): FIRST_TOKEN_SECONDS to the first text (or since the last liveness
    heartbeat while a reasoning model is actively thinking), STALL_SECONDS between texts, and
    TURN_SECONDS for the whole. Returns the seconds to the first text; raises Deadline, and
    Deadline(CUT) as soon as `cut` is set."""
    import time
    first: Optional[float] = None
    last_activity = t0
    if cut is None:
        try:
            while True:
                now = time.monotonic()
                left = TURN_SECONDS - (now - t0)
                wait = min(left, FIRST_TOKEN_SECONDS - (now - last_activity) if first is None else STALL_SECONDS)
                if left <= 0:
                    raise Deadline("overall deadline")
                try:
                    async with asyncio.timeout(max(0.0, wait)):
                        delta = await it.__anext__()
                except StopAsyncIteration:
                    return first
                except TimeoutError:
                    raise Deadline("overall deadline" if wait >= left else
                                   "first-token deadline" if first is None else "stall deadline") from None
                last_activity = time.monotonic()
                if delta:
                    if first is None:
                        first = round(last_activity - t0, 3)
                    on_text(str(delta))
        finally:
            with contextlib.suppress(Exception):
                await it.aclose()

    if cut.is_set():
        with contextlib.suppress(Exception):
            await it.aclose()
        raise Deadline(CUT)

    # Advance and close `it` inside one dedicated task so contextvars-backed context managers
    # (trace_call, ProfileScope, llm_correlation_context) enter and exit in the same Context.
    queue: asyncio.Queue[Tuple[str, Any]] = asyncio.Queue(maxsize=1)

    async def _pump() -> None:
        try:
            async for delta in it:
                await queue.put(("delta", delta))
            await queue.put(("end", None))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            await queue.put(("error", exc))
        finally:
            with contextlib.suppress(Exception):
                await it.aclose()

    pump = asyncio.create_task(_pump())
    stop = asyncio.create_task(cut.wait())
    try:
        while True:
            if cut.is_set():
                raise Deadline(CUT)
            now = time.monotonic()
            left = TURN_SECONDS - (now - t0)
            wait = min(left, FIRST_TOKEN_SECONDS - (now - last_activity) if first is None else STALL_SECONDS)
            if left <= 0:
                raise Deadline("overall deadline")
            get_task = asyncio.create_task(queue.get())
            try:
                done, _ = await asyncio.wait(
                    {get_task, stop},
                    timeout=max(0.0, wait),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except BaseException:
                get_task.cancel()
                with contextlib.suppress(BaseException):
                    await get_task
                raise
            if stop in done:
                get_task.cancel()
                with contextlib.suppress(BaseException):
                    await get_task
                raise Deadline(CUT)
            if get_task not in done:
                get_task.cancel()
                with contextlib.suppress(BaseException):
                    await get_task
                raise Deadline("overall deadline" if wait >= left else
                               "first-token deadline" if first is None else "stall deadline")
            kind, payload = get_task.result()
            if kind == "end":
                return first
            if kind == "error":
                raise payload
            last_activity = time.monotonic()
            if payload:
                if first is None:
                    first = round(last_activity - t0, 3)
                on_text(str(payload))
    finally:
        stop.cancel()
        with contextlib.suppress(BaseException):
            await stop
        if not pump.done():
            pump.cancel()
        with contextlib.suppress(BaseException):
            await pump


async def write_turn(slot: Slot, drawn: Drawn, sent: List[Dict[str, Any]], *, ask: Ask, a: int = 1,
                     project_id: Optional[int] = None, seen: Optional[set] = None,
                     landed: Optional[Callable[[Dict[str, Any]], bool]] = None,
                     cut: Optional[asyncio.Event] = None,
                     variety: float = DEFAULT_VARIETY) -> Turn:
    """One turn of a session: `sent` is what goes to the model, `drawn` this turn's seeds
    (numbered from `a`). Streamed where `ask` can stream (`ask.stream`), else the whole reply at
    once. Each variant is repaired and checked the moment its object completes, and handed to
    `landed` (which stores it; False: no room, the variant is dropped), so a picker sees the first
    one in under a second. `seen`: normalized texts the pool holds or removed (updated). `cut`:
    set, the turn ends at once with error CUT, keeping what landed (a background top-up giving
    its pool to More like these). Never raises: a failed call, a deadline or an unreadable reply
    keeps what landed before it."""
    import time
    from llm_http import StreamUnsupported
    from prompt_programs.fill import fix_articles
    out = Turn(asked=len(drawn.specs))
    seen = seen if seen is not None else set()
    keep = slot.keep()
    left, right = context_words(slot.prompt, slot.span)
    article = article_before(slot.prompt, slot.span, slot.words)
    before = slot.prompt[slot.prompt.rfind("\n", 0, slot.span[0]) + 1:slot.span[0]]
    taken: set = set()
    used: List[str] = []
    reader = ObjectReader()
    wrote = [False]   # any text at all came back (a refusal or a blank completion brings none)

    def index(obj: Dict[str, Any]) -> Optional[int]:
        n = obj.get("n")
        if isinstance(n, int) and not isinstance(n, bool) and 0 <= n - a < len(drawn.specs) and n - a not in taken:
            return n - a
        return next((i for i in range(len(drawn.specs)) if i not in taken), None)

    def take(obj: Dict[str, Any]) -> None:
        if isinstance(obj.get("variants"), list):   # the whole reply as one object, as an older format had it
            for it in obj["variants"]:
                if isinstance(it, dict):
                    take(it)
            obj = {"rejected": obj.get("rejected")} if "rejected" in obj else {}
        if "text" not in obj:
            if isinstance(obj.get("fixed"), str) and obj["fixed"].strip() and not out.fixed:
                out.fixed = _norm(obj["fixed"])
            if isinstance(obj.get("rejected"), list):
                out.rejected += [_norm(x) for x in obj["rejected"] if isinstance(x, str) and x.strip()]
            return
        i = index(obj)
        if i is None:
            out.dropped["extra"] += 1
            return
        taken.add(i)
        spec = drawn.specs[i]
        if not isinstance(obj.get("text"), str):
            out.dropped["missing"] += 1
            return
        fixed, did = repair(obj["text"], left, right, words=slot.words, article=article, before=before)
        fixed = fix_articles(fixed)   # "a off-center selfie" is stored as "an off-center selfie"
        out.repairs += bool(did)
        why = check(fixed, slot.words, keep, spec, cut="markup" in did, exact=slot.one, rejected=out.rejected)
        if not why and slot.kind_of and not slot.one and has_run(fixed, slot.words):
            why = "names it itself"   # Vary on a named thing: another one, never it (its own words, as a run)
        if not why and slot.brief and not slot.one and has_run(fixed, slot.words):
            why = "copies the description"   # the user's description as a run of words: no concrete variant
        if why:
            out.dropped[why] += 1
            return
        if _norm(fixed).lower() in seen:
            out.dropped["duplicate"] += 1
            return
        # Every seed it was given is what it is, unless the writer said it left that one out (its
        # "rejected" line): the writer decides what fits, and the picker's matches follow it.
        got = {k: v for k, v in spec.seeds().items() if not _seed_rejected(v, out.rejected)}
        idea = _norm(obj.get("idea") or "") if isinstance(obj.get("idea"), str) else ""
        if idea and idea.lower() != spec.core.lower():
            got["idea"] = idea
        v: Dict[str, Any] = {"text": fixed, "seeds": got}
        if spec.typical:
            v["typical"] = True
        if spec.tier_score is not None:
            v["score"] = round(spec.tier_score, 3)
        if landed is not None:
            try:
                if landed(v) is False:
                    out.dropped["no room"] += 1
                    return
            except Exception as e:   # storing one failing never loses the others
                log.warning(f"[variants] keeping a variant of {slot.words!r} failed: {e}")
                out.dropped["not stored"] += 1
                return
        seen.add(_norm(fixed).lower())
        if spec.descent:
            out.descents["seeded"] += 1
            out.descents["written"] += "descent" in got
        if idea:
            used.extend(x.strip().lower() for x in idea.split(";") if x.strip())
        out.variants.append(v)

    def on_text(delta: str) -> None:
        if delta.strip():
            wrote[0] = True
        for obj in reader.feed(delta):
            take(obj)

    def on_whole(reply: str) -> None:
        # A whole reply may be the old shape fenced more than once: an answer, talk, and another
        # answer (its last one counts), or one cut off inside its variants list (the closed ones).
        if reply.strip():
            wrote[0] = True
        objs = _objects(reply)
        full = [o for o in objs if isinstance(o.get("variants"), list)]
        cut = None if full else _cut_variants(reply)
        if full or cut is not None:
            for o in objs:
                if "rejected" in o and not isinstance(o.get("variants"), list):
                    take({"rejected": o["rejected"]})
            take(full[-1] if full else cut)
        else:
            on_text(reply)

    def on_end() -> None:
        tail = reader.rest()   # a streamed reply in the old shape, cut off before its object closed
        if tail:
            cut = _cut_variants(tail)
            if cut is not None:
                take(cut)

    t0 = time.monotonic()
    stream = getattr(ask, "stream", None)
    tokens_ = turn_tokens(len(drawn.specs))
    temp = variety_config(variety).temperature
    whole = stream is None
    try:
        if stream is not None:
            try:
                it = stream(sent, project_id, tokens_, temperature=temp).__aiter__()
                out.first = await _consume(it, on_text, t0, cut)
                out.streamed = True
            except StreamUnsupported:
                whole = True   # this provider answers whole: the same turn, all at once
        if whole:
            call = ask(sent, project_id, tokens_, temperature=temp)
            if cut is None:
                async with asyncio.timeout(TURN_SECONDS):
                    reply = await call
            else:   # a whole reply has nothing to keep once cut: it ends with nothing
                reply = await _whole_or_cut(call, cut)
            out.first = round(time.monotonic() - t0, 3)
            on_whole(str(reply or ""))
    except Deadline as e:
        out.error = str(e)
    except TimeoutError:
        out.error = "overall deadline"
    except Exception as e:   # a model slip or an unreachable model degrades: the slot stands as written
        out.error = f"{type(e).__name__}: {e}"[:200] or "call failed"
    if out.streamed or out.error:
        on_end()
    out.seconds = round(time.monotonic() - t0, 2)
    if out.error:
        log.warning(f"[variants] a turn for {slot.words!r} ended early ({out.error}); keeping {len(out.variants)}")
    if not taken and not out.error:
        out.error = "unreadable reply" if wrote[0] else EMPTY
    if len(taken) < len(drawn.specs):
        out.dropped["missing"] += len(drawn.specs) - len(taken)
    # A "rejected" line that came after the variants (a fork turn writes it last) takes the seeds it
    # names off the variants already kept: their records were stored as they landed, so the pool
    # applies these with them (variant_pools.VariantStore.variants).
    for v in out.variants:
        late = [k for k, val in v["seeds"].items() if k != "idea" and _seed_rejected(val, out.rejected)]
        if late:
            for k in late:
                v["seeds"].pop(k, None)
            out.descents["written"] -= "descent" in late
            out.unseeded[_norm(v["text"]).lower()] = late
    offered = [t for t, _ in drawn.ideas]
    rejected = {x.lower() for x in out.rejected}
    out.ideas = {"offered": len(offered),
                 "used": sum(1 for t in offered if t.lower() in used or any(has_run(v, t) for v in out.texts())),
                 "rejected": sum(1 for t in offered if _norm(t).lower() in rejected)}
    return out


async def _whole_or_cut(call: Any, cut: asyncio.Event) -> Any:
    """A whole reply within TURN_SECONDS (TimeoutError), or Deadline(CUT) the moment `cut` is set."""
    task = asyncio.ensure_future(call)
    stop = asyncio.ensure_future(cut.wait())
    try:
        done, _ = await asyncio.wait({task, stop}, timeout=TURN_SECONDS, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()
    if task in done:
        return task.result()
    task.cancel()
    with contextlib.suppress(BaseException):
        await task
    if stop in done:
        raise Deadline(CUT)
    raise TimeoutError


def split(drawn: Drawn, size: int = TURN) -> List[Drawn]:
    """A write's seeds as turns of at most `size` variants (short lists go with every turn).
    Seeds are drawn once for the whole write, so the turns spread across descents, aspects, cores
    and ideas as one call would."""
    n = len(drawn.specs)
    if n <= size:
        return [drawn]
    k = -(-n // size)
    bounds = [round(i * n / k) for i in range(k + 1)]
    return [Drawn(drawn.specs[a:b], drawn.short) for a, b in zip(bounds, bounds[1:])]


__all__ = ["AGE", "CUT", "DEFAULT_VARIETY", "EMPTY", "STAGE", "Ask", "Bank", "Deadline", "Drawn", "N_OTHER", "N_PERSON",
           "MIN_POOL", "MORE_TURNS", "ObjectReader", "Pins", "SHORTLIST", "Seeds", "VarietyConfig", "kind_seeds",
           "system_text", "typical_text", "Session", "Slot", "Spec", "TOPUP", "TURN", "Turn", "VARIANTS_VERSION",
           "age_stages", "asked_who", "opt_in_who", "age_years", "allowed_ages", "article_before", "ask_writer", "bank",
           "check", "clamp_variety", "context_words", "draw_seeds", "first_turn", "fork_first_turn", "fork_more_turn",
           "retry_note", "gender_mark", "keep_reminder", "seed_lines",
           "gender_needs", "has_run", "kept_chunks", "list_seeds", "slot_keep", "messages", "minor_line", "minor_words",
           "minors_lines", "young_line", "more_turn", "parse_reply", "person_seeds", "repair", "reply_text", "split",
           "stages_of", "tokens", "valid_category", "variety_bucket", "variety_config", "variety_mark", "write_turn",
           "year_ages"]
