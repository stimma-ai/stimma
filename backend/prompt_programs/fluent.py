"""What a prompt's slots draw from: their pools of variants, written in the background.

realize() asks `runtime_for()` for a prepared prompt's Variants: per slot its pool (or the
stand-in it had before an edit), the use counts and the user's choice. A recorded revision
replays the texts it drew.

When readings and their seeds land, `start_pools()` queues the first write of every pool the
prompt's slots need (variant_pools.PoolWriter). It returns at once; nothing waits for it. A
shipped draw is counted (`count_draw`), which tops a pool up when 80% of it has been drawn.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core.logging import get_logger
from prompt_programs.fill import ProgramError, Val, flatten, text_parts, tidy_text
from prompt_programs.variant_pools import (
    Choice, Job, Pick, PoolWriter, VariantStore, person_pickers, store_for, writer_for,
)
from prompt_programs.variants import DEFAULT_VARIETY, Slot, clamp_variety

log = get_logger(__name__)

# A revision records the judge it drew with. Drawing judged nothing, so only a revision
# drawn that way (or recording none) replays exactly.
UNJUDGED = (None, "null")
ENGINE = "variants-1"


def has_draws(entry: Dict[str, Any]) -> bool:
    """Whether a prepared prompt has anything to draw: a slot read, or a user list."""
    return any(s.get("state") == "ready" and not s.get("degraded") for s in entry.get("slots") or []) \
        or any(p.get("source") == "list" for p in entry.get("picks") or [])


def _store(profile_id: Optional[str]) -> Optional[VariantStore]:
    try:
        return store_for(profile_id)
    except Exception as e:   # no profile (scripts): slots stand as their words
        log.debug(f"[fluent] no variant store: {e}")
        return None


def _writer(profile_id: Optional[str]) -> Optional[PoolWriter]:
    try:
        return writer_for(profile_id)
    except Exception as e:
        log.debug(f"[fluent] no pool writer: {e}")
        return None


class Variants:
    """The options service a fill draws slots through (fill.OptionsService)."""

    def __init__(self, store: Optional[VariantStore], chosen: Optional[Dict[str, Choice]] = None,
                 fixed: Optional[Dict[str, str]] = None, variety: float = DEFAULT_VARIETY):
        self.store = store
        self.chosen = dict(chosen or {})
        self.fixed = dict(fixed or {})          # a replay's texts, per slot
        self.variety = clamp_variety(variety)
        self._overlay: Dict[str, Dict[str, int]] = {}   # draws already made in this batch, per pool

    def pool(self, slot: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        if self.store is None or not slot.get("pool"):
            return [], {}
        key = str(slot["pool"])
        got = self.store.variants(key)
        if not got and slot.get("stand_in"):
            key = str(slot["stand_in"])
            got = self.store.variants(key)
        uses = dict(self.store.uses(key))
        for t, n in self._overlay.get(key, {}).items():
            uses[t] = uses.get(t, 0) + n
        return got, uses

    def choice(self, slot_id: str) -> Choice:
        return self.chosen.get(slot_id) or Choice()

    def note(self, entry: Dict[str, Any], result: Any) -> None:
        """Count a batch's draw in memory, so the next draw of the batch takes another variant
        (generate-forever's buffer draws several at once, before any is counted on disk)."""
        from prompt_programs.seeding import age_pending
        pools = {s["id"]: s.get("pool") for s in entry.get("slots") or [] if not age_pending(entry, s["id"])}
        for d in getattr(result, "draws", []) or []:
            key = pools.get(d.id)
            if key and d.value and d.source in ("variant", "own", "pinned"):
                n = " ".join(str(d.value).split()).lower()
                bucket = self._overlay.setdefault(str(key), {})
                bucket[n] = bucket.get(n, 0) + 1


def runtime_for(entry: Dict[str, Any], *, chosen: Optional[Dict[str, Choice]] = None,
                profile_id: Optional[str] = None, project_id: Optional[int] = None,
                revision: Optional[Dict[str, Any]] = None, store: Optional[VariantStore] = None,
                variety: Optional[float] = None) -> Variants:
    """What realize() draws a prepared prompt's slots with. A recorded `revision` replays the
    texts it drew; one drawn by an earlier Fluent can't be redrawn (its image keeps its text)."""
    rev = revision if isinstance(revision, dict) else {}
    if rev.get("judge") not in UNJUDGED:
        raise ProgramError(f"This prompt was drawn with judge {rev.get('judge')}, which this version of Stimma doesn't "
                           "have, so it can't be replayed exactly.")
    fixed: Dict[str, str] = {}
    if rev:
        if rev.get("engine") != ENGINE:
            raise ProgramError("This image was drawn by an earlier Fluent; its prompt is kept as it was made, "
                               "and it can't be drawn again exactly.")
        fixed = {str(k): str(v.get("text")) for k, v in (rev.get("variants") or {}).items()
                 if isinstance(v, dict) and v.get("text")}
    v = clamp_variety(entry.get("variety") if variety is None else variety)
    return Variants(store if store is not None else _store(profile_id), chosen, fixed, variety=v)


def attach_writer(entry: Dict[str, Any], profile_id: Optional[str] = None) -> None:
    """Call from async code before realize() runs in a worker thread, so the pool writes a draw
    starts have the event loop to run on."""
    if has_draws(entry):
        _writer(profile_id)


attach_filler = attach_writer   # (its old name, for callers that start background work)


# --------------------------------------------------------------------------- writing pools

def slot_template(entry: Dict[str, Any], slot_id: str) -> str:
    """The prompt formatted with `slot_id` (and other ready slots/lists) masked as [Label],
    matching draw-time realized_text() normalization so 1-slot pre-scoring hits OnnxJudge._cache."""
    from prompt_programs.program import realized_text
    labels: Dict[str, str] = {str(s["id"]): str(s.get("label") or s.get("words") or s["id"])
                              for s in entry.get("slots") or [] if isinstance(s, dict) and s.get("id")}
    labels.update({str(l["id"]): str(l.get("label") or l["id"])
                   for l in entry.get("lists") or [] if isinstance(l, dict) and l.get("id")})
    if entry.get("segments"):
        sentinels: Dict[str, str] = {}

        def _val(cid: str) -> Val:
            tok = sentinels.get(cid)
            if tok is None:
                tok = f"STIMMA_SLOT_{len(sentinels)}_TOK"
                sentinels[cid] = tok
            return Val(cid, tok)

        parts = flatten(text_parts(entry, _val, held=[slot_id]))
        text = realized_text(tidy_text([t for t, _ in parts]))
        for cid, tok in sentinels.items():
            text = text.replace(tok, f"[{labels.get(cid, cid)}]")
        return text
    s = next((x for x in entry.get("slots") or [] if isinstance(x, dict) and x.get("id") == slot_id), None)
    prompt = str(entry.get("prompt") or "")
    if not s or not prompt:
        return ""
    label = labels.get(slot_id, str(s.get("words") or slot_id))
    span = s.get("span") or [0, 0]
    s0, s1 = int(span[0]), int(span[1])
    if 0 <= s0 < s1 <= len(prompt):
        tok = "STIMMA_SLOT_0_TOK"
        return realized_text(tidy_text([prompt[:s0] + tok + prompt[s1:]])).replace(tok, f"[{label}]")
    return ""


def slot_job(entry: Dict[str, Any], slot: Dict[str, Any], *, model: str = "", project_id: Optional[int] = None,
             profile_id: Optional[str] = None, scope_key: Optional[str] = None) -> Optional[Job]:
    """The write a slot's pool needs, or None while its seeds aren't narrowed yet (or it has no pool)."""
    from prompt_programs.seeding import seeds_of
    record = (entry.get("seeds") or {}).get(slot["id"])
    if not slot.get("pool") or record is None or slot["id"] in (entry.get("seeds_pending") or []):
        return None
    span = slot.get("span") or [0, 0]
    sl = Slot(words=slot["words"], prompt=str(entry.get("prompt") or ""), span=(int(span[0]), int(span[1])),
              kind=str(slot.get("kind") or "free"), category=str(slot.get("category") or ""),
              one=bool(slot.get("one")), kind_of=str(slot.get("kind_of") or ""), brief=bool(slot.get("brief")),
              elements=str(entry.get("elements") or ""))
    label = str(slot.get("label") or slot["words"])
    effective_scope = scope_key if scope_key is not None else entry.get("scope_key")
    effective_session = str(entry.get("session_id")) if entry.get("session_id") else None
    return Job(key=str(slot["pool"]), slot=sl, seeds=seeds_of(record), project_id=project_id, model=model,
               variety=clamp_variety(entry.get("variety")), label=label,
               template=slot_template(entry, str(slot["id"])),
               scope_key=str(effective_scope) if effective_scope else None,
               profile_id=profile_id,
               session_id=effective_session)


OPENING_NO_OUTFIT_NOTE = (
    "For this opening batch only, leave what they wear unspecified (later batches will vary outfits)."
)


def _is_outfit_bank(bank: Dict[str, Any]) -> bool:
    return str(bank.get("list") or "").startswith(("person.outfit", "clothing."))


def _opening_person_seeds(record: Dict[str, Any]) -> Any:
    """Seeds for a person's opening turn while idea/scene narrowings still run: omit pending banks
    and, whenever an outfit bank hasn't finished narrowing or scene-weighting, suppress outfit
    seeds, the 'what they wear' aspect, and typical dress so unnarrowed outfits never anchor the
    session."""
    from dataclasses import replace
    from prompt_programs.seeding import seeds_of

    banks = list(record.get("banks") or [])
    scene_pending = bool(record.get("scene_pending"))
    kept: List[Dict[str, Any]] = []
    outfit_omitted = False
    for b in banks:
        is_outfit = _is_outfit_bank(b)
        pending = bool(b.get("pending")) or (is_outfit and (scene_pending or (bool(b.get("phrase")) and b.get("narrowed") is None)))
        if pending:
            if is_outfit:
                outfit_omitted = True
            continue
        kept.append(b)
    seeds = seeds_of({**record, "banks": kept})
    if outfit_omitted:
        dropped = tuple(dict.fromkeys([*seeds.dropped, "what they wear"]))
        notes = tuple(dict.fromkeys([*seeds.notes, OPENING_NO_OUTFIT_NOTE]))
        seeds = replace(seeds, dropped=dropped, typical=False, notes=notes)
    return seeds


def early_job(entry: Dict[str, Any], slot: Dict[str, Any], *, model: str = "", project_id: Optional[int] = None,
              profile_id: Optional[str] = None, scope_key: Optional[str] = None) -> Optional[Job]:
    """While a slot's seeds are still narrowed, one opening turn, so it shows variants without
    waiting: it opens the pool's session, and the seeded first write continues it
    (variant_pools.PoolWriter.run); None when it must wait. Only once the prompt's ages are in
    (entry["ages"], seeding.narrow_seeds: whether a child is in it, which its writer is told,
    MINORS_POLICY.md). A slot that isn't a person, nor a list of what one wears or looks like
    (person., clothing.), opens unseeded, from its words and the prompt alone. A person opens only
    once their heritage, who and age are narrowed (seeding: the record's `opening`), seeded with
    those while omitting pending/unnarrowed outfit banks and outfit aspects so wrong outfits never
    anchor the session, and only an adult in a prompt with no one young. Structure only."""
    from prompt_programs.seeding import _people_like, age_pending
    from prompt_programs.variants import Seeds
    if scope_key or entry.get("scope_key"):
        return None   # Scoped Fluent sessions run 1 unified parent parse + 1 persistent fork per slot
    if not slot.get("pool") or slot["id"] not in (entry.get("seeds_pending") or []) or age_pending(entry, slot["id"]):
        return None
    record = (entry.get("seeds") or {}).get(slot["id"])
    if not isinstance(entry.get("ages"), dict) or not isinstance(record, dict) or record.get("minor"):
        return None
    person = _people_like(slot.get("kind")) or _people_like(record.get("kind"))
    if person:
        if not record.get("opening") or record.get("young") or entry["ages"].get("young"):
            return None
        seeds = _opening_person_seeds(record)
    else:
        if any(str(b.get("list") or "").startswith(("person.", "clothing.")) for b in record.get("banks") or []):
            return None   # what a person wears or looks like waits for their seeds
        seeds = Seeds(young=str(record.get("young") or ""))
    span = slot.get("span") or [0, 0]
    sl = Slot(words=slot["words"], prompt=str(entry.get("prompt") or ""), span=(int(span[0]), int(span[1])),
              kind=str(slot.get("kind") or "free"), category=str(slot.get("category") or ""),
              one=bool(slot.get("one")), kind_of=str(slot.get("kind_of") or ""), brief=bool(slot.get("brief")),
              elements=str(entry.get("elements") or ""))
    label = str(slot.get("label") or slot["words"])
    effective_scope = scope_key if scope_key is not None else entry.get("scope_key")
    effective_session = str(entry.get("session_id")) if entry.get("session_id") else None
    return Job(key=str(slot["pool"]), slot=sl, seeds=seeds, role="early", project_id=project_id, model=model,
               variety=clamp_variety(entry.get("variety")), label=label,
               template=slot_template(entry, str(slot["id"])),
               scope_key=str(effective_scope) if effective_scope else None,
               profile_id=profile_id,
               session_id=effective_session)


def _model(entry: Dict[str, Any]) -> str:
    return str(entry.get("model") or "")


def start_pools(entry: Dict[str, Any], *, profile_id: Optional[str] = None, project_id: Optional[int] = None,
                chosen: Optional[Dict[str, Choice]] = None, writer: Optional[PoolWriter] = None,
                retry: bool = False) -> List[str]:
    """Queue the first write of each read slot's pool that has none, and a batch for seeds the
    user picked that nothing in a pool matches yet. A write that failed is asked again only after a
    while, or at once with `retry` (an explicit retry). Returns the pool keys queued. Never calls
    a model itself and never raises."""
    out: List[str] = []
    try:
        w = writer or _writer(profile_id)
        if w is None:
            return out
        for s in entry.get("slots") or []:
            if s.get("state") != "ready" or s.get("degraded"):
                continue
            job = slot_job(entry, s, model=_model(entry), project_id=project_id, profile_id=profile_id)
            if job is None:
                early = early_job(entry, s, model=_model(entry), project_id=project_id, profile_id=profile_id)
                if early is not None and w.submit(early):
                    out.append(early.key)
                continue
            if w.submit(job, retry=retry):
                out.append(job.key)
            c = (chosen or {}).get(s["id"])
            if c is not None and w.picked(slot_job(entry, s, model=_model(entry), project_id=project_id, profile_id=profile_id), c):
                out.append(job.key)
    except Exception as e:
        log.warning(f"[fluent] couldn't start the pools of {entry.get('key')}: {e}")
    return out


def refused(fix: Any) -> Dict[str, List[str]]:
    """Per slot id, the values the judge refused and rerolled on the way to a shipped draw, as
    its fix record (fix.py) lists them round by round."""
    out: Dict[str, List[str]] = {}
    rounds = fix.get("rounds") if isinstance(fix, dict) else None
    for step in rounds if isinstance(rounds, list) else []:
        r = step.get("rerolled") if isinstance(step, dict) else None
        if not isinstance(r, dict):
            continue
        for x in [r, *(r.get("with") or [])]:
            if isinstance(x, dict) and x.get("id") and isinstance(x.get("value"), str) and x["value"].strip():
                out.setdefault(str(x["id"]), []).append(x["value"])
    return out


def count_draw(entry: Dict[str, Any], result: Any, *, profile_id: Optional[str] = None,
               project_id: Optional[int] = None, chosen: Optional[Dict[str, Choice]] = None,
               fix: Optional[Dict[str, Any]] = None) -> List[Tuple[str, str]]:
    """Count a shipped draw's variants (a generation, a buffered draw); a pool 80% drawn this
    round tops up in the background. A variant the judge refused on the way (`fix`, the draw's
    fix record) counts as one use too, so it rotates like the rest instead of leading the next
    draw again. Returns what the draw itself counted, (pool key, text) each, so a buffered draw
    dropped unshipped can be taken back (uncount); a refusal stays counted, since the judge's
    no stands whether or not its draw ships. Never raises."""
    counted: List[Tuple[str, str]] = []
    try:
        w = _writer(profile_id)
        if w is None:
            return counted
        slots = {s["id"]: s for s in entry.get("slots") or []}
        vetoed = refused(fix)
        for d in getattr(result, "draws", []) or []:
            s = slots.get(d.id)
            if s is None or not s.get("pool"):
                continue
            job = slot_job(entry, s, model=_model(entry), project_id=project_id, profile_id=profile_id)
            if job is None:
                continue
            choice = (chosen or {}).get(d.id)
            # Only a refused variant of the pool (or the user's own) counts, never the slot's own words.
            known = {" ".join(v["text"].split()).lower()
                     for k in (s.get("pool"), s.get("stand_in")) if k for v in w.store.variants(str(k))}
            known |= {" ".join(t.split()).lower() for t in (choice.add if choice else ())}
            shipped = " ".join(str(d.value or "").split()).lower()
            gone = [t for t in dict.fromkeys(vetoed.get(d.id) or [])
                    if " ".join(t.split()).lower() in known and " ".join(t.split()).lower() != shipped]
            if gone:
                w.store.mark_used(job.key, gone)
            pick = Pick(d.value, d.source, dict(d.seeds or {}))
            w.drew(job, pick, choice=choice)
            if pick.counted and pick.text:
                counted.append((job.key, str(pick.text)))
    except Exception as e:
        log.warning(f"[fluent] counting a draw of {entry.get('key')} failed: {e}")
    return counted


def uncount(counted: List[Tuple[str, str]], *, profile_id: Optional[str] = None) -> None:
    """Take back what count_draw counted for a draw that never shipped (generate-forever's
    buffer, dropped when what it was drawn for changed). Never raises."""
    if not counted:
        return
    try:
        store = _store(profile_id)
        if store is None:
            return
        by: Dict[str, List[str]] = {}
        for key, text in counted:
            by.setdefault(str(key), []).append(str(text))
        for key, texts in by.items():
            store.unmark_used(key, texts)
    except Exception as e:
        log.warning(f"[fluent] taking back a dropped draw's counts failed: {e}")


def slot_state(entry: Dict[str, Any], slot: Dict[str, Any], writer: Optional[PoolWriter]) -> str:
    """reading | writing | ready | as_written (stimma-plans VARIANTS_IMPL.md section 1)."""
    from prompt_programs.seeding import age_pending
    if slot.get("state") != "ready":
        return "reading"
    if slot.get("degraded"):
        return "as_written"
    if writer is None or not slot.get("pool") or age_pending(entry, str(slot.get("id") or "")):
        return "writing"
    return writer.state(str(slot["pool"]), slot.get("stand_in"))


async def more_like_these(entry: Dict[str, Any], slot_id: str, *, profile_id: Optional[str] = None,
                          project_id: Optional[int] = None, chosen: Optional[Dict[str, Choice]] = None) -> List[str]:
    """One more batch for a slot, awaited (the chooser's More like these): the new variants."""
    s = next((x for x in entry.get("slots") or [] if x.get("id") == slot_id), None)
    if s is None:
        raise ProgramError("That part of the prompt isn't there any more.")
    job = slot_job(entry, s, model=_model(entry), project_id=project_id, profile_id=profile_id)
    w = _writer(profile_id)
    if job is None or w is None:
        return []
    c = (chosen or {}).get(slot_id)
    if c is not None:
        job.pins = c.pins
    return await w.more(job)


# --------------------------------------------------------------------------- what a picker shows

def pool_view(entry: Dict[str, Any], chosen: Optional[Dict[str, Choice]] = None, *, profile_id: Optional[str] = None,
              project_id: Optional[int] = None) -> Dict[str, Any]:
    """Per slot what its picker shows (VARIANTS_IMPL.md section 4): its state, its variants with
    their seeds and use counts, the user's own, the choice as read, and for a person the descent
    and gender pickers. Starts any write it needs; never calls a model or waits."""
    chosen = dict(chosen or {})
    store, writer = _store(profile_id), _writer(profile_id)
    start_pools(entry, profile_id=profile_id, project_id=project_id, chosen=chosen, writer=writer)
    rt = Variants(store, chosen)
    out: Dict[str, Any] = {}
    busy: List[str] = []
    for s in entry.get("slots") or []:
        sid = s["id"]
        c = chosen.get(sid) or Choice()
        from prompt_programs.seeding import age_pending
        pending_age = age_pending(entry, sid)
        variants, uses = (
            rt.pool(s)
            if s.get("state") == "ready" and not s.get("degraded") and not pending_age
            else ([], {})
        )
        have = {" ".join(v["text"].split()).lower() for v in variants}
        listed = [{"text": v["text"], "seeds": dict(v.get("seeds") or {}),
                   "uses": uses.get(" ".join(v["text"].split()).lower(), 0), "own": False} for v in variants]
        listed += [{"text": t, "seeds": {}, "uses": uses.get(" ".join(t.split()).lower(), 0), "own": True}
                   for t in c.add if " ".join(t.split()).lower() not in have]
        # (an unseeded opening turn shown while its seeds are narrowed: the rest is coming)
        more = bool(not pending_age and writer is not None and s.get("pool") and (writer.busy(str(s["pool"])) or (
            variants and sid in (entry.get("seeds_pending") or []) and not writer.first_written(str(s["pool"])))))
        if more:
            busy.append(sid)
        from prompt_programs.variants import slot_keep
        keep = slot_keep(s["words"], category=str(s.get("category") or ""), kind=str(s.get("kind") or ""),
                         one=bool(s.get("one")), kind_of=str(s.get("kind_of") or ""), brief=bool(s.get("brief")))
        removed_count = (
            0
            if pending_age
            else (len(store.removed(str(s["pool"]))) if store is not None and s.get("pool") else 0)
        )
        view: Dict[str, Any] = {"kind": "variants", "state": slot_state(entry, s, writer), "more": more, "keep": keep,
                                "variants": listed, "options": [v["text"] for v in listed], "chosen": c.to_dict(),
                                **({"removed_count": removed_count} if removed_count else {})}
        from prompt_programs.seeding import _people_like
        # (one specific someone has no heritage, gender or age to pick: they are who the words say)
        if _people_like(s.get("kind")) and not s.get("degraded") and not s.get("one"):
            record = (entry.get("seeds") or {}).get(sid) or {}
            banks = {b.get("role"): b for b in record.get("banks") or []}
            fits = (banks.get("descent") or {}).get("narrowed")
            gfits = (banks.get("gender") or {}).get("narrowed")
            from prompt_programs.seeding import age_choices
            from prompt_programs.vocab import vocabulary
            # the rows of what was seeded (a couple's who they are, an elf's clan, no heritage for a
            # robot), and while the seeds aren't in yet, the rows the kind's first rules draw
            kind = vocabulary().kind(s.get("kind"))
            first = {r.role: r.list for r in reversed(kind.draws) if isinstance(r.list, str)} if kind else {}
            heritage = (banks.get("descent") or {}).get("list") if record else (kind.heritage_lists()[:1] or [""])[0]
            view["person"] = person_pickers(variants, c, fits=fits if isinstance(fits, list) else None,
                                            gender_fits=gfits if isinstance(gfits, list) else None,
                                            ages=age_choices(record),
                                            gender_list=(banks.get("gender") or {}).get("list") if record else first.get("who"),
                                            descent=heritage or None,
                                            age="age" in banks or (not record and "age" in first))
            seeds_pending = sid in (entry.get("seeds_pending") or [])
            if (seeds_pending and not record.get("opening")) or (not record and entry.get("reading")):
                view["person_pending"] = True
        out[sid] = view
    return {"choices": out, "more": busy}


__all__ = ["ENGINE", "Variants", "attach_filler", "attach_writer", "count_draw", "early_job", "has_draws", "refused", "more_like_these",
           "pool_view", "runtime_for", "slot_job", "slot_state", "slot_template", "start_pools", "uncount"]
