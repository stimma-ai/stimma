"""What a slot's variants are seeded with: its reading's lists, narrowed by the slot's words.

A slot's reading (reader.py) says what it is; `plan` turns that into the vocabulary lists that
seed its writes (variants.Seeds), each with the words that narrow it, by its kind's draw rules
(vocab/kinds/<kind>.json `draws`, kinds.DrawRule): which list plays which role (heritage, who,
age, core, each, idea), chosen by which answers of the reading, narrowed by which words. A person,
an animal, a camera and a light are kinds written that way; a pack adds others. The engine's own
two kinds stay here:

- a slot bound to one list (`list`): that list, narrowed by its words, one value per variant as
  its core;
- a free slot: the lists the reader names for it, as ideas.

`narrow_seeds` answers every plan's narrowing with the words-only question (narrow.subset:
shared across prompts, cached once), reads what the prompt states of the scene for lists held
for a setting (a light that places the scene outdoors), the heritage's place context (the
context table that weights its list, places.py), and, beside all of those, how old the prompt's
people read (ages.py; the minors rules, stimma-plans
MINORS_POLICY.md): one flag for the whole prompt, kept in every slot's record (young, and a
child's own ages) and in entry["ages"]. The answers are kept in the entry (`entry["seeds"][slot id]`);
`seeds_of` builds the writer's Seeds from them. A narrowing not asked yet holds that slot's
first write (`entry["seeds_pending"]`; a slot that isn't a person shows one unseeded turn
meanwhile once the ages are in, fluent.early_job); one that failed or keeps nothing drops that
list's seeds, never the slot.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.logging import get_logger
from prompt_programs import variants as V

log = get_logger(__name__)

SEEDS_VERSION = "seeds-12"   # seeds-12: in a Fluent session a person's ages are the years their words say (ages.reading_batch), never every adult age for a stated one. seeds-11: a person's stated hair, any of its length, texture, color or style, draws no hair seed at all (a detail's group goes whole). seeds-10: scene-narrowed lists and scene givers see the full prompt (all lines and notes); opening person records mark pending banks/scene so early_job omits unnarrowed outfits. seeds-9: a person's stated look draws no seed (but age and descent, which narrow their lists as before), and stated skin with no stated descent narrows the heritage list. seeds-8: a named thing the user chose to vary (reader: kind_of) seeds no member lists: its writer names other members of that kind. seeds-7: a part naming one specific thing seeds no member of its kind (a person: only their age, for the minors rules). seeds-6: a person carries whether their role and place imply their dress (the typical share). seeds-5: a person is pinned child, teenager or adult by the natural reading of the whole prompt (ages.py), and one young flag holds for every slot of the prompt; a child or teenager draws their stage's ages, child words and no build. seeds-4: ages under 18 count only after the model says yes, the prompt's own words make this person a child or a teenager. seeds-3: kinds and their draw rules are vocabulary data; a heritage's place is its table's. seeds-2: groups, heritage, scene-narrowed clothes, hairstyle and light

# A draw rule's role as the bank records it (the roles' older names, which stored records and the picker use).
BANK_ROLE = {"heritage": "descent", "who": "gender", "age": "age", "core": "core", "each": "each", "idea": "idea"}


class ReadingError(ValueError):
    """A reading its seeds can't be planned from (the reader checks for these before it caches)."""


def _leaf(lid: Any) -> Any:
    from prompt_programs.vocab import vocabulary
    leaf = vocabulary().get(lid) if isinstance(lid, str) else None
    if leaf is None:
        raise ReadingError(f"{lid!r} is not a list")
    return leaf


def _answer(got: Dict[str, Any], kind: Any, key: str) -> Any:
    """A reading's answer to one of its kind's questions, its default when it gives none."""
    q = kind.question(key) if kind is not None else None
    v = got.get(key)
    if q is not None and q.type == "choice":
        return v if isinstance(v, str) and v else q.default
    return v if v is not None else ""


def _holds(got: Dict[str, Any], kind: Any, cond: Dict[str, Any], every: bool) -> bool:
    """Whether a rule's when (every condition) or unless (any) holds for a reading. A condition is
    {key: [answers]} (a list answer: any of its items) or {key: "answered"}. Structure only: the
    reading's answers, never the slot's words."""
    def one(key: str, want: Any) -> bool:
        v = _answer(got, kind, key)
        if want == "answered":
            from prompt_programs.variants import _answered
            return _answered(v)
        wants = {str(x) for x in (want if isinstance(want, (list, tuple)) else [want])}
        items = v if isinstance(v, (list, tuple)) else [v]
        return bool(wants & {str(x) for x in items})
    if not cond:
        return every
    got_ = [one(str(k), w) for k, w in cond.items()]
    return all(got_) if every else any(got_)


def _phrase(spec: Any, stated: Dict[str, str], words: str) -> str:
    if spec == "words":
        return words
    if not isinstance(spec, dict):
        return ""
    said = stated.get(str(spec.get("stated") or ""), "")
    if spec.get("or") == "words":
        return said or words
    if spec.get("join") == "words":
        # the stated words read with the slot's words, unless they are in them already ("young woman")
        return words if not said or said.lower() in words.lower() else f"{said}, {words}"
    return said


def _rule_lists(rule: Any, kind: Any, got: Dict[str, Any], vary: Sequence[str]) -> List[str]:
    """The lists a draw rule names for a reading: an id; the list an answer names (or its
    default); a field of the chosen option (a sort of being's heritage list); a detail's list (only
    when it varies, or nothing is said to vary); each varied detail's list, in the reading's order."""
    lst = rule.list
    if isinstance(lst, str):
        return [lst]
    if "answer" in lst:
        q = kind.question(str(lst["answer"]))
        v = str(got.get(lst["answer"]) or "")
        if q is not None and v in q.also:
            return []
        v = v or str(lst.get("default") or "")
        return [v] if v else []
    if "option" in lst:
        q = kind.question(str(lst["option"]))
        o = q.option(str(_answer(got, kind, q.key))) if q is not None else None
        v = getattr(o, str(lst.get("field") or "heritage"), "") if o is not None else ""
        return [v] if v else []
    if "detail" in lst:
        d = kind.details.get(str(lst["detail"]))
        if d is None or (vary and d.name not in vary):
            return []
        return [d.list]
    if lst.get("varied"):
        return [kind.details[d].list for d in vary if d in kind.details]
    return []


STATED_DRAWN = ("age", "descent")   # a person's stated details that still narrow their lists; any other stated look draws no seed


def kind_plan(kind: Any, reading: Dict[str, Any], words: str) -> Dict[str, Any]:
    """A reading of a declared kind as banks, by the kind's draw rules in order. A part that names
    one specific someone or something (reader: names "one") draws no member of its kind: only its
    age list stays, read with the minors rules and never drawn per variant (variants.kind_seeds)."""
    got = reading.get(kind.id) if isinstance(reading.get(kind.id), dict) else {}
    noun = str(got.get("noun") or kind.noun_default or words)
    stated = {str(k): str(v) for k, v in (got.get("stated") or {}).items() if str(v).strip()}
    vary = [str(d) for d in got.get("vary") or []]
    looks = dict(stated) if kind.id == "person" else {}
    skin_only = bool(looks.get("skin")) and not looks.get("descent")
    if looks:
        # What the prompt states of how a person looks draws no seed (a seed for it could only
        # contradict it), except age and descent, which narrow their lists by the stated words.
        # vary is never left empty: an empty list draws every detail (no rule draws "face").
        # A detail in a group (a person's hair: length, texture, color, style) goes with the whole
        # group: a seed for the hair's style beside the prompt's "long red hair" contradicts it.
        said = {kind.details[d].group for d in looks if d in kind.details and kind.details[d].group}
        vary = [d for d in vary or list(kind.details)
                if (d not in looks and not (d in kind.details and kind.details[d].group in said)) or d in STATED_DRAWN] or ["face"]
        if skin_only:
            stated["descent"] = looks["skin"]   # the heritages that fit the stated skin, never named by it
    banks: List[Dict[str, Any]] = []
    heritage_key = ""
    one = is_one(reading)
    others = has_others(reading)
    for rule in kind.draws:
        if not _holds(got, kind, rule.when, True) or _holds(got, kind, rule.unless, False):
            continue
        if (one or others) and rule.role != "age":
            continue
        for lid in _rule_lists(rule, kind, got, vary):
            if any(b["role"] == BANK_ROLE[rule.role] and b["list"] == lid for b in banks):
                continue   # one bank per list and role: a pack's rule and the reader's choice may name the same list
            where = {}
            for f, w in rule.where.items():
                v = _answer(got, kind, str(w["answer"])) if isinstance(w, dict) else w
                if v:
                    where[f] = v
            about = rule.about.replace("{noun}", noun).replace("{words}", words)
            extra = {k: v for k, v in (("label", rule.label), ("say", rule.say), ("show", rule.show))
                     if rule.role in ("who", "each") and v}
            _add(banks, BANK_ROLE[rule.role], lid, _phrase(rule.phrase, stated, words), about, where or None,
                 age=rule.role == "age", scene=rule.scene, extra=extra)
            if rule.role == "heritage" and isinstance(rule.phrase, dict):
                heritage_key = str(rule.phrase.get("stated") or "")
    said = {q.key: str(got.get(q.key) or "").strip() for q in kind.questions if q.type == "context"}
    answers = {q.key: got[q.key] for q in kind.questions if q.key in got and q.type in ("choice", "words", "part", "list")}
    answers.update({f"stated_{d}": w for d, w in looks.items()})   # the aspects' conditions and the writer's note
    return {"kind": kind.id, "banks": banks,
            "stated_descent": bool(heritage_key and stated.get(heritage_key)) and not skin_only,
            "answers": answers, **({"one": True} if one else {}), **({"kind_of": True} if others else {}),
            **({"said": {k: v for k, v in said.items() if v}} if any(said.values()) else {}),
            **({"people": answers["people"]} if str(answers.get("people") or "") not in ("", "one") else {})}


def _add(banks: List[Dict[str, Any]], role: str, lid: str, phrase: str = "", about: str = "",
         where: Optional[Dict[str, str]] = None, age: bool = False, scene: bool = False,
         extra: Optional[Dict[str, Any]] = None) -> None:
    leaf = _leaf(lid)
    if where:
        where = {f: p for f, p in where.items() if p in leaf.local_facets.get(f, ()) or f in leaf.facets}
    banks.append({"role": role, "list": leaf.id, "phrase": phrase.strip(), "about": about,
                  **({"where": where} if where else {}), **({"age": True} if age else {}),
                  **({"scene": True} if scene else {}), **(extra or {})})


def plan(reading: Dict[str, Any], words: str = "") -> Dict[str, Any]:
    """The lists a reading seeds from: {"kind", "banks": [{"role", "list", "phrase", "about",
    "where", "age"}], "stated_descent", "answers"}. role: descent (the heritage role), gender (who),
    age, core, each or idea. phrase: the words that narrow it ("" for the whole list). where: a
    facet filter ({"presentation": "feminine"}). age: read with the minors rules in its line.
    ReadingError for a reading that names a list there isn't. Plain data, no model."""
    from prompt_programs.vocab import vocabulary
    vocab = vocabulary()
    kind = reading.get("kind")
    if kind not in vocab.kind_names():
        raise ReadingError(f"kind {kind!r} is not one of {vocab.kind_names()}")
    got = reading.get(kind) if isinstance(reading.get(kind), dict) else {}
    words = words or str(reading.get("words") or "")
    if vocab.kind(kind) is not None:
        return kind_plan(vocab.kind(kind), reading, words)
    banks: List[Dict[str, Any]] = []
    if is_one(reading):
        return {"kind": kind, "banks": banks, "one": True}   # one specific thing: no members of its kind to seed
    if has_others(reading):
        return {"kind": kind, "banks": banks, "kind_of": True}   # the writer names other members of its kind
    if kind == "list":
        p = got.get("presentation") if got.get("presentation") in ("feminine", "masculine") else ""
        _add(banks, "core", str(got.get("list")), words, str(got.get("about") or words), {"presentation": p} if p else None)
        return {"kind": kind, "banks": banks}
    # Narrowed by the words like any other list: "sports car" keeps the kinds of sports car of a
    # road vehicle list, not a tractor or a city bus (a seed that contradicts the words sends the
    # writer arguing with itself). A list the words say nothing about keeps every value.
    about = str(got.get("about") or words)
    for lid in (got.get("lists") or [])[:3]:
        try:
            _add(banks, "idea", str(lid), words, about)
        except ReadingError:
            continue   # a list the vocabulary no longer has
    return {"kind": kind, "banks": banks}


def is_one(reading: Any) -> bool:
    """Whether a reading names one specific thing to show in different ways (reader: names "one")."""
    return isinstance(reading, dict) and reading.get("names") == "one"


def has_others(reading: Any) -> bool:
    """Whether a reading is of a named thing the user chose to vary (reader: kind_of): its
    variants are other members of the kind it is one of, which no list seeds."""
    return isinstance(reading, dict) and bool(reading.get("kind_of"))


def seeds_of(record: Dict[str, Any]) -> V.Seeds:
    """The writer's seeds from a slot's narrowed plan (entry["seeds"][slot id])."""
    from prompt_programs.vocab import vocabulary
    banks = record.get("banks") or []
    stated = record.get("stated") or None
    minor = tuple(record.get("minor") or ())
    young = str(record.get("young") or "")

    def narrowed(b: Dict[str, Any]) -> Optional[List[str]]:
        n = b.get("narrowed")
        return list(n) if isinstance(n, list) else None
    kind = vocabulary().kind(record.get("kind"))
    folded = bool(record.get("folded"))
    if record.get("kind_of"):
        return V.Seeds(minor=minor, young=young, folded=folded)   # other members of its kind, named by the writer
    if kind is not None:
        by = {b["role"]: b for b in banks if b["role"] in ("descent", "gender", "age")}
        age = by.get("age")
        who = by.get("gender")
        return V.kind_seeds(
            kind, heritage=(by["descent"]["list"], narrowed(by["descent"])) if "descent" in by else None,
            stated_descent=bool(record.get("stated_descent")),
            who=(who["list"], narrowed(who)) if who else None,
            ages=narrowed(age) if age is not None and age.get("narrowed") is not None else None, age_role=age is not None,
            ideas=[(b["list"], narrowed(b)) for b in banks if b["role"] == "idea"],
            cores=[(b["list"], narrowed(b)) for b in banks if b["role"] == "core"],
            each=[(b, narrowed(b)) for b in banks if b["role"] == "each"],
            stated=stated, minor=minor,
            answers=record.get("answers") or ({"people": record["people"]} if record.get("people") else {}),
            place=record.get("place") if isinstance(record.get("place"), dict) else None, young=young,
            one=bool(record.get("one")), folded=folded,
            gender_pinned=bool(who and any(str(v).lower() != "any" for v in (who.get("where") or {}).values())))
    cores = [b for b in banks if b["role"] == "core"]
    lists = [(b["list"], narrowed(b)) for b in (cores or banks)]
    if record.get("one"):
        return V.Seeds(minor=minor, young=young, one=True, folded=folded)
    return V.list_seeds(lists, single=bool(cores) and len(lists) == 1, minor=minor, stated=stated, young=young, folded=folded)


def age_basis(record: Optional[Dict[str, Any]]) -> Tuple[Optional[List[str]], Tuple[str, ...]]:
    """(fits, minor) of a person's age from their narrowed plan: their ages (None while they aren't
    there or when the narrowing failed: every adult age) and their ages under 18 (record["minor"]:
    a child or a teenager by the reading). The same ages seeds_of gives the writer, so a picked
    stage or year always has ages to seed. No ages at all where their words say one the reading
    gave no years for, a child's too, though the writer still keeps to their stage's."""
    record = record if isinstance(record, dict) else {}
    age = next((b for b in record.get("banks") or [] if b.get("role") == "age"), None)
    fits = age.get("narrowed") if age is not None and isinstance(age.get("narrowed"), list) else None
    return fits, tuple(record.get("minor") or ()) if fits != [] else ()


def age_choices(record: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Numeric age bands, restricted to the same ages the writer may seed."""
    from prompt_programs.age_bands import bands
    return bands(*age_basis(record))


# --------------------------------------------------------------------------- narrowing, in the background

def _people_like(kind: Any) -> bool:
    """A kind seeded with a heritage, a who value or an age (a person): its age is read with the
    minors rules (kinds.Kind.people_like)."""
    from prompt_programs.vocab import vocabulary
    k = vocabulary().kind(kind)
    return bool(k is not None and k.people_like)


def _contexts(entry: Dict[str, Any]) -> Dict[str, str]:
    """Per slot (by id), the full prompt (comment lines and all non-comment lines): what scene-
    narrowed lists (outfit, hairstyle, light), scene givers, and ages are read in. A reading kept
    through an edit uses its `seen` (notes, line, and the rest of the prompt)."""
    from prompt_programs.slots import is_comment
    lines = str(entry.get("prompt") or "").split("\n")
    seg_notes = [str(sg.get("text") or "").strip() for sg in entry.get("segments") or [] if sg.get("kind") == "comment"]
    prompt_notes = [ln.strip() for ln in lines if ln.strip() and is_comment(ln)]
    notes = list(dict.fromkeys([*seg_notes, *prompt_notes]))
    body = [ln.strip() for ln in lines if ln.strip() and not is_comment(ln)]
    out: Dict[str, str] = {}
    for s in entry.get("slots") or []:
        seen = s.get("seen")
        if isinstance(seen, dict):
            seen_notes = [str(t).strip() for t in seen.get("notes") or [] if str(t).strip()]
            seen_line = str(seen.get("line") or "").strip()
            rest_src = seen.get("read_rest") if "read_rest" in seen else seen.get("rest")
            seen_rest = [ln.strip() for ln in str(rest_src or "").split("\n") if ln.strip()]
            parts = [p for p in dict.fromkeys([*seen_notes, seen_line, *seen_rest]) if p]
            out[s["id"]] = "\n".join(parts)
        elif body or notes:
            slot_line = lines[s["line"] - 1].strip() if isinstance(s.get("line"), int) and 0 < s["line"] <= len(lines) else ""
            parts = [p for p in dict.fromkeys([*notes, *(body or ([slot_line] if slot_line else []))]) if p]
            out[s["id"]] = "\n".join(parts)
    return out


def _scene_givers(leaves: Sequence[Any]) -> List[Any]:
    """The lists that read what a prompt states of the scene for the facets these lists take."""
    from prompt_programs.vocab import vocabulary
    vocab = vocabulary()
    takes = {f for lf in leaves for f in lf.takes if vocab.scope(f) == "scene"}
    return sorted((g for g in vocab.leaves.values() if g.stated and set(g.gives) & takes), key=lambda g: g.id)


def reading_text(entry: Dict[str, Any]) -> str:
    """The prompt as the age questions read it (ages.py): every line and note, each slot as its words."""
    from prompt_programs.slots import unwrap_slots
    return unwrap_slots(str(entry.get("prompt") or "")).strip()


def stage_ages(stage: str, narrowed: Optional[Sequence[str]]) -> List[str]:
    """A child's or a teenager's ages: what their age narrowing kept of that stage, else the
    stage's own (a child 2 to 12, a teenager 13 to 17: the age list's tags)."""
    from prompt_programs.vocab import AGE_LIST, vocabulary
    leaf = vocabulary().get(AGE_LIST)
    if leaf is None:
        return []
    tag = "teen" if stage == "teenager" else "child"
    of = [v for v in leaf.values if v.minor and tag in (v.tags.get("age") or ())]
    kept = [v.text for v in of if v.text in set(narrowed or ())]
    if kept:
        return kept
    return [v.text for v in of if tag in (v.tags.get(V.STAGE) or ())] or [v.text for v in of]


def _years_ages(span: Optional[Sequence[int]]) -> Optional[List[str]]:
    """The age list's values from one age to another ([24, 24]: "24-year-old"); None for no span."""
    return V.year_ages(range(span[0], min(span[1], 150) + 1)) if span else None


def adult_ages(narrowed: Optional[Sequence[str]]) -> Optional[List[str]]:
    """An adult's ages: what their narrowing kept of the adult ages, every adult age when it kept
    only younger ones, None (no age seeds) when it has no answer."""
    from prompt_programs.vocab import AGE_LIST, minor_ages, vocabulary
    if narrowed is None:
        return None
    young = set(minor_ages(list(narrowed)))
    kept = [t for t in narrowed if t not in young]
    if kept:
        return kept
    leaf = vocabulary().get(AGE_LIST)
    return [v.text for v in leaf.values if not v.opt_in] if leaf is not None else None


def staged_who(bank: Dict[str, Any], kind: Any, stage: str) -> Dict[str, Any]:
    """A who bank (a gender, who a couple is) moved to the list its rule names for a child or a
    teenager (vocab/kinds/<kind>.json who rule `stages`), its narrowed values mapped by the
    stage list's shared facet (the gender a value stands for). Unchanged when the rule names none."""
    from prompt_programs.vocab import vocabulary
    rule = next((r for r in getattr(kind, "draws", ()) if r.role == "who" and r.list == bank.get("list")), None)
    lid = (rule.stages if rule is not None else {}).get(stage)
    vocab = vocabulary()
    to, src = vocab.get(lid) if lid else None, vocab.get(bank.get("list"))
    if to is None or src is None:
        return bank
    facet = next(iter(to.shares), "") if getattr(to, "shares", None) else ""
    facet = facet or next(iter(to.local_facets), "")
    n = bank.get("narrowed")
    if isinstance(n, list):
        want = {str(x) for t in n for v in [src.value(t)] if v is not None for x in (v.tags.get(facet) or ())}
        mapped = [v.text for v in to.values if want & {str(x) for x in (v.tags.get(facet) or ())}]
    else:
        mapped = None
    return {**bank, "list": to.id, "narrowed": mapped, "stage_of": bank.get("list")}


def young_marks(record: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    """What a slot's pool is written for, as the minors rules set it (variant_pools.pool_key): the
    person's ages under 18, and the youngest stage of a young prompt. A pool written for one never
    stands in for another (slots._stand_ins)."""
    record = record if isinstance(record, dict) else {}
    return tuple(sorted([*(record.get("minor") or ()), *([f"~{record['young']}"] if record.get("young") else [])]))


async def narrow_seeds(entry: Dict[str, Any], cache: Any, ask: Any, project_id: Optional[int] = None,
                       seconds: float = 180.0, early: Any = None, *, fold_narrowing: bool = False) -> None:
    """Narrow every ready slot's seed lists (plan) into entry["seeds"], read how old the prompt's
    people are (entry["ages"]), and list the slots whose answers
    aren't all in yet in entry["seeds_pending"]. `ask=None` reads the cache only. A question asked
    and failed, or past `seconds`, drops that list's seeds (an age: no age seeds), never the slot.
    `early(seeds, pending, ages)`: called once the ages are in while narrowing still runs, with
    what is known then (the early unseeded writes wait for the ages: fluent.early_job). Never raises.

    When `fold_narrowing=True` (the Fluent session path), per-list `narrow.subset` and scene-giver
    LLM calls are skipped and folded into the forked variant writer; deterministic `where` filters,
    minors policy (`ages.reading_batch` in one parent turn), adult open-age seeding, stated-descent
    omission, and `places` heritage weighting all still run.

    The minors rules (stimma-plans MINORS_POLICY.md), from the reading of ages.py, asked beside the
    narrowing: each person part's and anyone in the prompt's, read in the whole prompt, so a person
    is pinned once as a child, a teenager or an adult (an adult when vague or with no answer). When
    anyone reads child or teenager the prompt is young: every slot, on any line, drops adult-only
    values and its writer is told; a child or a teenager draws their stage's ages, child words for
    who they are and no build."""
    from prompt_programs import ages as A
    from prompt_programs.narrow import subset
    from prompt_programs.places import default_place, place_for
    from prompt_programs.vocab import AGE_LIST, minor_ages, tags_match, vocabulary
    vocab = vocabulary()
    try:
        home = default_place()
    except Exception:   # no settings (scripts): no default place
        home = None
    readings = {r.get("n"): r for r in (entry.get("readings") or {}).get("slots") or [] if isinstance(r, dict)}
    contexts = _contexts(entry)
    jobs: Dict[Tuple[str, str, str, str], "asyncio.Future[Optional[List[str]]]"] = {}

    def job(lid: str, phrase: str, about: str = "", prompt: str = "") -> "asyncio.Future[Optional[List[str]]]":
        k = (lid, phrase.strip().lower(), about, prompt)
        if k not in jobs:
            jobs[k] = asyncio.ensure_future(subset(vocab.leaves[lid], phrase, cache, ask, project_id, about, k[3],
                                                   scene=bool(prompt) and lid != AGE_LIST))
        return jobs[k]

    plans: Dict[str, Dict[str, Any]] = {}
    words: Dict[str, str] = {}
    asks: Dict[str, List[Tuple[Dict[str, Any], "asyncio.Future"]]] = {}
    scene: Dict[str, List[Tuple[Any, "asyncio.Future"]]] = {}
    for s in entry.get("slots") or []:
        r = readings.get(s.get("n"))
        if s.get("state") != "ready" or s.get("degraded") or r is None:
            continue
        try:
            p = plan(r, s["words"])
        except ReadingError as e:
            log.info(f"[seeds] {s['words']!r} has nothing to seed from: {e}")
            continue
        plans[s["id"]], words[s["id"]] = p, s["words"]
        if not fold_narrowing:
            ctx = contexts.get(s["id"], s["words"])
            asks[s["id"]] = [(b, job(b["list"], b["phrase"], b["about"], ctx if b.get("age") or b.get("scene") else ""))
                             for b in p["banks"] if b["phrase"]]
            givers = _scene_givers([vocab.leaves[b["list"]] for b in p["banks"]])
            scene[s["id"]] = [(g, job(g.id, ctx, f"the {g.label.lower()} of the scene")) for g in givers]
    if not plans:
        entry["seeds"], entry["seeds_pending"], entry["ages"] = {}, [], None
        return
    text = reading_text(entry)
    people = {sid: words[sid] for sid, p in plans.items() if _people_like(p["kind"])}
    if fold_narrowing:
        years: Dict[str, Optional[List[int]]] = {}
        if ask is not None:
            rd, any_, known = await A.reading_batch(people, text, cache, ask, project_id, timeout=seconds, years=years)
        else:
            rd, any_, known = await A.reading_batch(people, text, cache, None, project_id, years=years)
        entry["seeds"], entry["seeds_pending"], entry["ages"] = _folded_records(
            plans, people, rd, any_, known, home, years
        )
        return
    # The age reading, beside the narrowing (never after it): each person's and anyone in the
    # prompt's at once.
    stage_f = {sid: asyncio.ensure_future(A.reading(w, text, cache, ask, project_id)) for sid, w in people.items()}
    anyone_f = asyncio.ensure_future(A.reading(A.ANYONE, text, cache, ask, project_id))
    age_fs = [*stage_f.values(), anyone_f]
    every = [*jobs.values(), *age_fs]
    loop = asyncio.get_running_loop()
    until = loop.time() + seconds
    if early is not None and jobs:
        await asyncio.wait(age_fs, timeout=seconds)
        # Once the ages are in, a look each time what can start changes as the narrowings land: a
        # slot whose answers are all in starts its first write, and a person whose heritage, who
        # and age are in opens with one seeded turn while their other lists are narrowed.
        shown: Any = None
        while all(f.done() for f in age_fs):
            left = [f for f in jobs.values() if not f.done()]
            if not left:
                break
            snap = _records(entry, plans, asks, scene, stage_f, anyone_f, ask, home, final=False, opening=True)
            look = (tuple(snap[1]), tuple(sorted(sid for sid, r in snap[0].items() if r.get("opening"))))
            if look != shown:
                shown = look
                try:
                    early(*snap)
                except Exception as e:   # only means no early look
                    log.debug(f"[seeds] no early look: {e}")
            if until - loop.time() <= 0:
                break
            await asyncio.wait(left, timeout=max(0.0, until - loop.time()), return_when=asyncio.FIRST_COMPLETED)
    done, _ = await asyncio.wait(every, timeout=max(0.0, until - loop.time()))
    for f in every:
        if f not in done:
            f.cancel()
    entry["seeds"], entry["seeds_pending"], entry["ages"] = _records(entry, plans, asks, scene, stage_f, anyone_f,
                                                                      ask, home, final=True)


def age_pending(entry: Dict[str, Any], sid: str) -> bool:
    """True when ``sid`` is still waiting on age classification (prompt-wide ``anyone`` or its own
    person stage), so its minors context is not yet known and automatic pool draws must wait."""
    if sid not in (entry.get("seeds_pending") or []):
        return False
    ages = entry.get("ages")
    if not isinstance(ages, dict):
        return True
    if "anyone" in ages and ages.get("anyone") is None:
        return True
    people = ages.get("people")
    if isinstance(people, dict) and sid in people and people[sid] is None:
        return True
    return False


def _folded_records(
    plans: Dict[str, Dict[str, Any]],
    people: Dict[str, str],
    rd: Dict[str, Optional[str]],
    any_: Optional[str],
    known: bool,
    home: Any,
    years: Dict[str, Optional[List[int]]],
) -> Tuple[Dict[str, Any], List[str], Optional[Dict[str, Any]]]:
    """Build `(seeds, pending, ages)` when seed narrowing is folded into the forked writer. `years`:
    each person's years as the age reading gives them (ages.parse_years), within their stage."""
    from prompt_programs import ages as A
    from prompt_programs.places import place_for
    from prompt_programs.vocab import tags_match, vocabulary

    vocab = vocabulary()
    state: Optional[Dict[str, Any]] = None
    if known:
        every = [*rd.values(), any_]
        young = any(v in A.YOUNG for v in every)
        state = {
            "v": A.AGES_VERSION,
            "people": rd,
            "anyone": any_,
            "young": young,
            "youngest": "child" if "child" in every else "teenager" if young else None,
        }
    out: Dict[str, Any] = {}
    pending: List[str] = []
    for sid, p in plans.items():
        waiting = (state is None) or (any_ is None) or (sid in people and rd.get(sid) is None)
        banks: List[Dict[str, Any]] = []
        for b in p["banks"]:
            leaf = vocab.leaves[b["list"]]
            n: Optional[List[str]] = None
            if b["role"] == "descent" and b["phrase"]:
                # Stated descent or skin tone: don't inject contradicting world-wide descents.
                n = []
            elif b.get("where"):
                within = [v.text for v in leaf.values if tags_match(v.tags, b["where"])]
                n = within or None
            banks.append({**b, "narrowed": n})
        record: Dict[str, Any] = {"folded": True}
        stage = rd.get(sid) if sid in people else None
        if state is not None:
            if state["young"]:
                record["young"] = state["youngest"]
            if sid in people and stage is not None:
                record["stage"] = stage
            kind = vocab.kind(p["kind"])
            i = next((idx for idx, b in enumerate(banks) if b["role"] == "age"), None)
            span = years.get(sid)
            fits = set(_years_ages(span) or ())
            # The words say an age the reading gave no years for: they stand as written, with none
            # to pick, never every age.
            unsure = not span and (span == [] or bool((p.get("answers") or {}).get("stated_age")))
            if stage in A.YOUNG:
                grown = {lid for r in getattr(kind, "draws", ()) if r.adults for lid in _rule_lists(r, kind, {}, [])}
                banks = [b for b in banks if b["list"] not in grown]
                i = next((idx for idx, b in enumerate(banks) if b["role"] == "age"), None)
                if i is not None:
                    got = stage_ages(stage, list(fits))
                    banks[i] = {**banks[i], "narrowed": [] if unsure or (span and not fits & set(got)) else got}
                    record["minor"] = got
                banks = [staged_who(b, kind, stage) if b["role"] == "gender" else b for b in banks]
            elif i is not None:
                adults = [v.text for v in vocab.leaves[banks[i]["list"]].values if not v.opt_in]
                banks[i] = {**banks[i], "narrowed": [t for t in adults if t in fits] if span or unsure else adults}
        heritage = next((b["list"] for b in banks if b["role"] == "descent"), "")
        said = next(iter((p.get("said") or {}).values()), "")
        place = place_for(said, home, heritage) if heritage else None
        out[sid] = {
            "v": SEEDS_VERSION,
            "kind": p["kind"],
            "banks": banks,
            "stated_descent": p.get("stated_descent", False),
            **({"one": True} if p.get("one") else {}),
            **({"kind_of": True} if p.get("kind_of") else {}),
            **({"people": p["people"]} if p.get("people") else {}),
            **({"answers": p["answers"]} if p.get("answers") else {}),
            **({"place": place} if place else {}),
            **record,
        }
        if waiting:
            pending.append(sid)
    return out, pending, state


def _records(entry: Dict[str, Any], plans: Dict[str, Dict[str, Any]], asks: Dict[str, Any], scene: Dict[str, Any],
             stage_f: Dict[str, "asyncio.Future"], anyone_f: "asyncio.Future", ask: Any, home: Any, final: bool,
             opening: bool = False) -> Tuple[Dict[str, Any], List[str], Optional[Dict[str, Any]]]:
    """(seeds, pending, ages) from the answers in so far: `final`, an answer not in is a failure
    (or, cache-only, not known yet); else not in yet. `opening` (before the end): a person whose
    ages, heritage, who and age answers are in but not some idea or each list, or what the prompt
    states of the scene, still pending, is marked `opening` with those lists whole: what their
    one seeded opening turn draws from (fluent.early_job) while the rest is narrowed."""
    from prompt_programs import ages as A
    from prompt_programs.places import place_for
    from prompt_programs.vocab import minor_ages, tags_match, vocabulary
    vocab = vocabulary()

    def answer(f: "asyncio.Future") -> Tuple[bool, Any]:
        """(answered, result): a cache-only miss, or one not in yet before the end, isn't answered;
        a failure is, with nothing."""
        if not f.done() or f.cancelled():
            return final and ask is not None, None
        try:
            got = f.result()
        except Exception:
            return True, None
        return (got is not None or ask is not None), got

    # The prompt's ages: None while any answer isn't in.
    rd: Dict[str, Optional[str]] = {}
    known = True
    for sid, f in stage_f.items():
        ok, rd[sid] = answer(f)
        known = known and ok
    ok, any_ = answer(anyone_f)
    known = known and ok
    state: Optional[Dict[str, Any]] = None
    if known:
        every = [*rd.values(), any_]
        young = any(v in A.YOUNG for v in every)
        state = {"v": A.AGES_VERSION, "people": rd, "anyone": any_, "young": young,
                 "youngest": "child" if "child" in every else "teenager" if young else None}
    out: Dict[str, Any] = {}
    pending: List[str] = []
    for sid, p in plans.items():
        waiting = state is None
        held = False   # an answer not in yet that an opening turn can't do without
        scene_pending = False
        banks = []
        for b in p["banks"]:
            leaf = vocab.leaves[b["list"]]
            n: Optional[List[str]] = None
            bank_pending = False
            if b["phrase"]:
                f = next(f for bb, f in asks[sid] if bb is b)
                answered, n = answer(f)
                if not answered:
                    waiting = True
                    held = held or b["role"] not in ("idea", "each")
                    bank_pending = opening and not final
                elif n is None:
                    n = None if b["role"] == "age" else []   # failed: an age seeds nothing, a list drops
                    if b["role"] == "age":
                        b = {**b, "failed": True}
            if b.get("where"):
                within = [v.text for v in leaf.values if tags_match(v.tags, b["where"])]
                n = [t for t in (n if n is not None else within) if t in set(within)] or (n if n is not None else None)
            banks.append({**b, "narrowed": n, **({"pending": True} if bank_pending else {})})
        stated: Dict[str, List[str]] = {}
        for g_, f in scene.get(sid, []):
            answered, got = answer(f)
            if not answered:
                waiting = True
                if opening and not final:
                    scene_pending = True
            elif got and set(got) != {v.text for v in g_.eligible()}:
                for facet in g_.gives:
                    fam = {x for t in got for x in (g_.context_tags(t, facet) or ())}
                    if fam:
                        stated[facet] = sorted(fam)
        record: Dict[str, Any] = {}
        stage = rd.get(sid) if sid in stage_f else None
        if state is not None:
            if state["young"]:
                record["young"] = state["youngest"]
            if sid in stage_f:
                record["stage"] = stage or "adult"
            kind = vocab.kind(p["kind"])
            i = next((i for i, b in enumerate(banks) if b["role"] == "age"), None)
            if stage in A.YOUNG:
                # A child or a teenager: their stage's ages, child words for who they are, no build.
                grown = {lid for r in getattr(kind, "draws", ()) if r.adults for lid in _rule_lists(r, kind, {}, [])}
                banks = [b for b in banks if b["list"] not in grown]
                i = next((i for i, b in enumerate(banks) if b["role"] == "age"), None)
                if i is not None:
                    got = stage_ages(stage, banks[i]["narrowed"])
                    banks[i] = {**banks[i], "narrowed": got}
                    record["minor"] = got
                banks = [staged_who(b, kind, stage) if b["role"] == "gender" else b for b in banks]
            elif i is not None and minor_ages(banks[i]["narrowed"] or []):
                banks[i] = {**banks[i], "narrowed": adult_ages(banks[i]["narrowed"]), "adult": True}
        heritage = next((b["list"] for b in banks if b["role"] == "descent"), "")
        said = next(iter((p.get("said") or {}).values()), "")
        place = place_for(said, home, heritage) if heritage else None
        out[sid] = {"v": SEEDS_VERSION, "kind": p["kind"], "banks": banks, "stated_descent": p.get("stated_descent", False),
                    **({"one": True} if p.get("one") else {}), **({"kind_of": True} if p.get("kind_of") else {}),
                    **({"people": p["people"]} if p.get("people") else {}),
                    **({"answers": p["answers"]} if p.get("answers") else {}),
                    **({"place": place} if place else {}),
                    **({"stated": stated} if stated else {}), **record}
        if waiting:
            pending.append(sid)
            if opening and not final and state is not None and not held and sid in stage_f:
                out[sid]["opening"] = True
                if scene_pending:
                    out[sid]["scene_pending"] = True
    return out, pending, state


__all__ = ["BANK_ROLE", "ReadingError", "SEEDS_VERSION", "adult_ages", "age_basis", "age_choices", "is_one", "kind_plan",
           "has_others", "narrow_seeds", "plan", "reading_text", "seeds_of", "stage_ages", "staged_who", "young_marks"]
