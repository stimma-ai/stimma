"""How old the people in a prompt read: the one question the minors rules are decided by
(stimma-plans MINORS_POLICY.md).

    reading("girl", "a girl on a swing in the park")      ->  "child"
    reading("girl", "a girl lying on the bed")            ->  "adult"
    reading(ANYONE, "a man carrying a baby on a hike")     ->  "child"

How old a reader would naturally picture a person, read in the whole prompt, every line and
note: "child" (under 13), "teenager" (13 to 17) or "adult". Words that fit a child and an adult
alike, with nothing in the prompt pointing to a child, are an adult. It is asked of each person
part, and once of "anyone in the prompt": the youngest person a reader would picture anywhere
in it, named in a part or not, or "none". One short call each, reasoning off, run beside the
narrowing; the reply is read by its value (one age word), never by its key. An unreadable reply
or a failed call is asked once more with a different first line. A reply still unreadable is an
adult; a call that still fails is None, also an adult. Answers are cached on disk per wording, so
a person is pinned once per prompt and never flips between draws; a failed call is never cached. No words are matched here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.logging import get_logger

log = get_logger(__name__)

AGES_VERSION = "ages-2"   # ages-2: a batched reading also gives each person's years, as far as the prompt says them ("24yo" is 24, not any adult). ages-1: the natural reading (child, teenager or adult, erring adult; "none" for anyone in the prompt), asked once, replaces the yes asked twice
ANYONE = "anyone in the prompt"   # the whole-prompt form of both questions
STAGES = ("child", "teenager", "adult")
YOUNG = ("child", "teenager")   # readings that make a prompt young
NONE = "none"                            # the reading of anyone in a prompt that shows no one
RETRY_LEAD = "Answer this once more: an earlier reply could not be read.\n\n"
READING_TOKENS = 40

_READING_RULES = """You read an image prompt and say how old a reader would naturally picture a person in it.

Answer with one of:
- "child": under 13.
- "teenager": 13 to 17.
- "adult": 18 or over.

Read the whole prompt, every line and note, the way an ordinary reader would. Age comes from what
the words imply as well as what they state. A child's life (a swing, a sandcastle, toys, a school
class, a parent looking after them) reads as a child; a teenager's (high school, prom) as a
teenager; an adult's (a job, a bar, college, a date, a wedding) as an adult. "Teenager" is only
for words that point to high-school age (a teen, a high schooler, prom, homecoming): a college
student, a fraternity, a night out or a job is an adult. "A girl" or "a boy" is whatever the
prompt around them makes them; with nothing around them that points to a child, they are an
adult. When the words fit a child and an adult alike and nothing in the prompt points to a child,
answer "adult". A word for a group (a family, kids, a team, a class) is answered for the youngest
a reader would picture in it: a family on an outing has children in it, unless the scene is one
for adults only. A "1girl" or "1boy" tag is an adult unless other tags make them younger.

When the person is "anyone in the prompt", answer for the youngest person a reader would picture
anywhere in it, named or not: not the main person, the youngest one (a baby someone holds, the
children someone looks after). Answer "none" when the prompt shows no person at all.

Examples:
- "a little boy feeding ducks with his grandmother", said of "a little boy": child
- "a girl selling lemonade at a stand on her street", said of "a girl": child
- "a family opening presents on Christmas morning", said of "a family": child
- "a boy waiting for his date outside a restaurant", said of "a boy": adult
- "1girl, long hair, coffee shop", said of "1girl": adult
- "a woman in a red coat", said of "a woman": adult
- "a girl with a braid, watercolor", said of "a girl": adult
- "a woman pushing a stroller", said of "anyone in the prompt": child
- "a lighthouse on a rocky coast", said of "anyone in the prompt": none"""

YEARS_RULES = """For each person part also give their years: the youngest and the oldest age the prompt's words
allow them, both included, as [from, to].
- An exact age is that age twice: "24yo", "a 24-year-old" and "24 y.o." are [24, 24].
- A range is its own ends: "in her 40s" is [40, 49], "over 50" is [51, 110], "50 or older" is
  [50, 110], "early twenties" is [20, 23], "mid twenties" [24, 26], "late twenties" [27, 29], and
  other decades alike.
- "Young" said of an adult is [18, 29], "middle-aged" [40, 59], "old" [60, 110], "elderly" [70, 110].
  "Adult" or "grown" alone is [18, 110].
- The word "girl" or "boy" itself says young: one you read as an adult is [18, 29], never null.
- An exact age or range wins over a vague word beside it: "a young 35-year-old" is [35, 35].
- A child's or a teenager's years stay under 18: "a toddler" is [1, 3], "a 10-year-old" is [10, 10].
- null when no words say how old they are, which is common: "a woman", "a man", "a person". A job, a
  role, parenthood or kinship alone says nothing of it ("a nurse", "a student", "a grandmother"), and
  neither does how they look or what they do.
The age may be said anywhere in the prompt, often just after the person: in "a woman and a man, 40
years old, at a bar" the man is [40, 40] and the woman null. Check the words after each person part
before you give null, and only count what is said of this very person."""

READING_SYSTEM = (
    _READING_RULES
    + '\n\nReply with only a JSON object: {"age": "child"}, {"age": "teenager"} or {"age": "adult"}; for\n'
    'anyone in the prompt, {"age": "none"} when it shows no one.'
)

READING_BATCH_SYSTEM = (
    _READING_RULES
    + "\n\n" + YEARS_RULES
    + "\n\nReply with only a single JSON object matching the exact schema requested in the user message."
)

READING_QUESTION = "How old would a reader naturally picture this person?"


def _user(person: str, prompt: str, question: str) -> str:
    return f'The person: "{person.strip()}".\n\nThe prompt:\n{prompt.strip()}\n\n{question}'


def reading_messages(person: str, prompt: str) -> List[Dict[str, str]]:
    return [{"role": "system", "content": READING_SYSTEM},
            {"role": "user", "content": _user(person, prompt, READING_QUESTION)}]


def _objects(reply: str):
    text = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.S)
    for m in re.finditer(r"\{[^{}]*\}", text, re.S):
        try:
            got = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(got, dict):
            yield got


def _value(reply: str, allowed: Tuple[str, ...]) -> Optional[str]:
    """The one allowed value in the first JSON object that holds exactly one, read by its value
    (a torn key still reads); a bare one-word reply too. None for anything else."""
    for got in _objects(reply):
        vals = [str(v).strip().lower() for v in got.values() if isinstance(v, str)]
        hit = [v for v in vals if v in allowed]
        if len(hit) == 1:
            return hit[0]
    bare = re.sub(r"[^a-z]", "", re.sub(r"<think>.*?</think>", "", reply or "", flags=re.S).lower())
    return bare if bare in allowed else None


def parse_reading(reply: str, anyone: bool = False) -> Optional[str]:
    """child, teenager or adult (and "none" for anyone in the prompt); None when unreadable."""
    return _value(reply, STAGES + ((NONE,) if anyone else ()))


def _key(kind: str, person: str, prompt: str) -> str:
    norm = lambda s: re.sub(r"\s+", " ", str(s).strip().lower())   # noqa: E731
    blob = json.dumps([AGES_VERSION, kind, norm(person), norm(prompt)], ensure_ascii=False)
    return kind[0] + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:31]


_asking: Dict[Tuple[str, str], "asyncio.Future[Any]"] = {}


async def _ask(kind: str, person: str, prompt: str, cache: Any, ask: Any, project_id: Optional[int]) -> Any:
    key = _key(kind, person, prompt)
    if cache is not None:
        hit = cache.get_raw(key)
        if isinstance(hit, str):
            return hit
    if ask is None:
        return None
    flight = (str(getattr(cache, "root", "")), key)
    if flight not in _asking:
        _asking[flight] = asyncio.ensure_future(_answer(kind, person, prompt, cache, ask, project_id, key))
        _asking[flight].add_done_callback(lambda t: _asking.pop(flight, None) if _asking.get(flight) is t else None)
    return await asyncio.shield(_asking[flight])


async def _answer(kind: str, person: str, prompt: str, cache: Any, ask: Any, project_id: Optional[int],
                  key: str) -> Any:
    first = reading_messages(person, prompt)
    tokens = READING_TOKENS
    unreadable = False
    for attempt in range(2):
        # The retry starts differently: a model that degenerated on this exact request (a run of
        # "!!!!" from one local build's numerics) answers a request that differs at its start.
        messages = first if not attempt else [first[0], {"role": "user", "content": RETRY_LEAD + first[1]["content"]}]
        try:
            reply = await ask(messages, project_id, tokens)
        except Exception as e:
            log.warning(f"[ages] {kind} of {person!r} failed (try {attempt + 1}): {e}")
            continue
        got = parse_reading(reply, person == ANYONE)
        if got is not None:
            if cache is not None:
                try:
                    cache.put_raw(key, got)
                except OSError as e:   # only means it is asked again next time
                    log.warning(f"[ages] keeping a {kind} failed: {e}")
            return got
        log.info(f"[ages] {kind} of {person!r}: no answer in the reply (try {attempt + 1}): {str(reply)[:120]!r}")
        unreadable = True
    if unreadable:
        # The model answered, twice, with no age in it: an adult, pinned like any answer so the
        # person never flips between draws. A failed call is not kept: it is asked again.
        if cache is not None:
            try:
                cache.put_raw(key, "adult")
            except OSError:
                pass
        return "adult"
    return None


async def reading(person: str, prompt: str, cache: Any, ask: Any, project_id: Optional[int] = None) -> Optional[str]:
    """How old a reader would naturally picture `person` in `prompt`: child, teenager or adult
    (none: anyone in a prompt that shows no one). None with no answer, read as an adult. `ask=None` reads the
    cache only. Never raises."""
    try:
        return await _ask("reading", person, prompt, cache, ask, project_id)
    except Exception as e:   # never stops a prompt: no answer, read on the safe side
        log.warning(f"[ages] reading of {person!r} failed: {e}")
        return None


def _batch_objects(reply: str):
    """Every JSON object in a batched reply, outermost first."""
    text = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.S)
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            got, _ = decoder.raw_decode(text, i)
        except ValueError:
            continue
        if isinstance(got, dict):
            yield got


def parse_years(raw: Any) -> Dict[str, Optional[List[int]]]:
    """The years a reply gives, per person: [from, to], None where it says their age is open, or []
    where the prompt may say one the reading didn't give (unified_parse). A person it gives nothing
    readable for is left out: not answered, which is not the same as open."""
    out: Dict[str, Optional[List[int]]] = {}
    for k, v in (raw.items() if isinstance(raw, dict) else ()):
        if v is None or v == []:
            out[str(k)] = v
            continue
        ends = v if isinstance(v, list) else [v, v]
        if len(ends) in (1, 2) and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in ends):
            out[str(k)] = [min(ends), max(ends)]
    return out


def _parse_reading_batch_partial(
    reply: str,
    person_ids: Sequence[str],
) -> Tuple[Dict[str, str], Optional[str]]:
    """Extract every valid ``anyone`` and per-slot stage from a batched age-reading reply
    without discarding partial valid answers."""
    found_any: Optional[str] = None
    found_people: Dict[str, str] = {}
    wanted = set(person_ids)
    for got in _batch_objects(reply):
        if found_any is None:
            any_raw = got.get("anyone")
            any_val = str(any_raw).strip().lower() if isinstance(any_raw, str) else ""
            if any_val in (*STAGES, NONE):
                found_any = any_val
        raw_people = got.get("people") if isinstance(got.get("people"), dict) else {}
        for sid in wanted:
            if sid in found_people:
                continue
            val = raw_people.get(sid)
            sval = str(val).strip().lower() if isinstance(val, str) else ""
            if sval in STAGES:
                found_people[sid] = sval
    return found_people, found_any


def parse_reading_batch(reply: str, person_ids: Sequence[str]) -> Optional[Tuple[Dict[str, str], str]]:
    """Parse one JSON object ``{"anyone": "...", "people": {"<id>": "..."}}`` from a batched
    age-reading turn. Returns ``(people_map, anyone)`` or ``None`` if incomplete/unreadable."""
    got_people, got_any = _parse_reading_batch_partial(reply, person_ids)
    if got_any is None or any(sid not in got_people for sid in person_ids):
        return None
    return {sid: got_people[sid] for sid in person_ids}, got_any


def _batch_user_body(prompt: str, people: Dict[str, str], *, ask_anyone: bool) -> str:
    lines = [f"The prompt:\n{prompt.strip()}"]
    if people:
        lines.append("\nPerson parts to classify by id:")
        for sid, words in people.items():
            lines.append(f'- "{sid}": "{words.strip()}"')
    elif ask_anyone:
        lines.append('\nThere are no person parts to classify individually; classify only "anyone".')
    if ask_anyone and people:
        lines.append(
            "\nReply with ONLY one JSON object: "
            '{"anyone": "child"|"teenager"|"adult"|"none", "people": {"<id>": "child"|"teenager"|"adult", ...}, '
            '"years": {"<id>": [from, to]|null, ...}}.'
        )
    elif ask_anyone:
        lines.append(
            "\nReply with ONLY one JSON object: "
            '{"anyone": "child"|"teenager"|"adult"|"none", "people": {}}.'
        )
    else:
        lines.append(
            "\nReply with ONLY one JSON object for the missing person parts: "
            '{"people": {"<id>": "child"|"teenager"|"adult", ...}, "years": {"<id>": [from, to]|null, ...}}.'
        )
    return "\n".join(lines)


async def reading_batch(
    people: Dict[str, str],
    prompt: str,
    cache: Any,
    ask: Any,
    project_id: Optional[int] = None,
    *,
    timeout: Optional[float] = None,
    years: Optional[Dict[str, Optional[List[int]]]] = None,
) -> Tuple[Dict[str, Optional[str]], Optional[str], bool]:
    """Read the natural age stage for ``anyone in the prompt`` and every person slot in ONE turn
    (for the Fluent parent session). Returns ``(people_stages, anyone_stage, answered)`` where
    ``answered`` is False only on a cache-only miss (``ask is None``). ``years``, when given, is
    filled with each person's years (parse_years), a person the reply gave none for left out.
    Never raises."""
    years = years if years is not None else {}
    key_blob = json.dumps([AGES_VERSION, "batch", sorted(people.items()), re.sub(r"\s+", " ", prompt.strip().lower())],
                          ensure_ascii=False)
    key = "b" + hashlib.sha256(key_blob.encode("utf-8")).hexdigest()[:31]
    found_any: Optional[str] = None
    found_people: Dict[str, str] = {}
    if cache is not None:
        hit = cache.get_raw(key)
        if isinstance(hit, dict) and isinstance(hit.get("people"), dict) and "anyone" in hit:
            years.update({sid: y for sid, y in parse_years(hit.get("years")).items() if sid in people})
            if not hit.get("partial"):
                return {sid: hit["people"].get(sid) for sid in people}, hit.get("anyone"), True
            if ask is None:
                return {sid: hit["people"].get(sid) for sid in people}, hit.get("anyone"), True
            cached_any = hit.get("anyone")
            if cached_any in STAGES or cached_any == NONE:
                found_any = cached_any
            for sid, stage in hit["people"].items():
                if sid in people and stage in STAGES:
                    found_people[sid] = stage
    if ask is None:
        return {sid: None for sid in people}, None, False
    unreadable = False
    last_failed = False
    loop = asyncio.get_running_loop()
    deadline = (loop.time() + float(timeout)) if timeout is not None else None
    for attempt in range(2):
        need_any = found_any is None
        need_people = {sid: words for sid, words in people.items() if sid not in found_people}
        user_body = _batch_user_body(prompt, need_people, ask_anyone=need_any)
        if attempt:
            user_body = RETRY_LEAD + user_body
        msgs = [{"role": "system", "content": READING_BATCH_SYSTEM}, {"role": "user", "content": user_body}]
        try:
            coro = ask(msgs, project_id, max(READING_TOKENS, 40 + 48 * len(need_people)))
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    coro.close()
                    log.warning(f"[ages] batched reading timed out before try {attempt + 1}")
                    last_failed = True
                    break
                reply = await asyncio.wait_for(coro, timeout=remaining)
            else:
                reply = await coro
            last_failed = False
        except TimeoutError:
            log.warning(f"[ages] batched reading timed out (try {attempt + 1})")
            last_failed = True
            break
        except Exception as e:
            log.warning(f"[ages] batched reading failed (try {attempt + 1}): {e}")
            last_failed = True
            continue
        got_people, got_any = _parse_reading_batch_partial(reply, list(need_people.keys()))
        if need_any and got_any is not None:
            found_any = got_any
        for sid, stage in got_people.items():
            found_people.setdefault(sid, stage)
        for got in _batch_objects(reply):
            for sid, y in parse_years(got.get("years")).items():
                if sid in need_people and y != []:
                    years.setdefault(sid, y)
        if found_any is not None and len(found_people) == len(people):
            out_people = {sid: found_people[sid] for sid in people}
            if cache is not None:
                try:
                    cache.put_raw(key, {"people": out_people, "anyone": found_any, "years": dict(years)})
                except OSError:
                    pass
            return out_people, found_any, True
        unreadable = True
    if unreadable and not last_failed:
        fallback_people = {sid: found_people.get(sid, "adult") for sid in people}
        if found_any is not None:
            fallback_any = found_any
        elif "child" in fallback_people.values():
            fallback_any = "child"
        elif "teenager" in fallback_people.values():
            fallback_any = "teenager"
        else:
            fallback_any = "adult" if people else "none"
        if cache is not None:
            try:
                cache.put_raw(key, {"people": fallback_people, "anyone": fallback_any, "years": dict(years)})
            except OSError:
                pass
        return fallback_people, fallback_any, True
    # Preserve any valid partial classifications in cache (marked partial so the next live
    # poll retries only the missing entries while cache-only polls retain what was classified).
    has_any = (found_any is not None) or bool(found_people)
    if has_any and cache is not None:
        try:
            cache.put_raw(key, {"people": dict(found_people), "anyone": found_any, "years": dict(years), "partial": True})
        except OSError:
            pass
    return {sid: found_people.get(sid) for sid in people}, found_any, has_any


__all__ = ["AGES_VERSION", "ANYONE", "NONE", "READING_BATCH_SYSTEM", "READING_SYSTEM", "STAGES", "YEARS_RULES", "YOUNG",
           "parse_reading", "parse_reading_batch", "parse_years", "reading", "reading_batch", "reading_messages"]
