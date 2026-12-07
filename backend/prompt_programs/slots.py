"""Slots: the parts of a prompt the user marked to vary, as <words> or <label: words>.

    dorm room with a <young man>, lit by <light>
    <subject 1: young woman in a coat> talking to <subject 2: older barista>

A slot is `<` + 2 to 200 characters + `>` on one line, with none of `< > { } [ ] | # =`,
not starting with `/` after trimming, containing at least one letter, not a bare math
comparison (`x < 5 and y > 2`), and not right after a letter, digit, `_` or `<`. Leading
and trailing spaces inside `< ... >` are allowed and trimmed. Slots are not looked for on
comment lines, inside [verbatim], inside {a|b} lists and {{name}}s, or on model input
references (<Picture 1>, <image2>, <Video 1>, <Audio 1>) or technical tags (<lora:...>,
<https://...>, <mailto:...>, <user@example.com>). frontend/src/utils/promptSyntax.ts finds
them the same way; both sides are tested against frontend/src/utils/slotGrammar.cases.json.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.logging import get_logger

log = get_logger(__name__)

SLOT_RE = re.compile(r"(?<![<\w])<([^<>{}\[\]|#=\n]{2,200})>")

# An input reference as models write them: <Picture 1> (MiniMax H3), <image1> (Qwen-Image).
REFERENCE_RE = re.compile(r"(?<![<\w])<(?:picture|image|img|video|audio|frame|mask|ref|reference)[ _-]?\d{1,2}>", re.IGNORECASE)

# Technical tags that use `<...>` syntax and must never be treated as slots.
TECH_TAG_RE = re.compile(
    r"(?<![<\w])<(?:(?:lora|lyco|hypernet|embedding|ti):[^><\n]+|https?://[^><\n]+|mailto:[^><\n]+|[^><\s\n]+@[^><\s\n]+)>",
    re.IGNORECASE,
)

_BARE_MATH_RE = re.compile(r"^\d+(?:\.\d+)?\s+(?:and|or)\b", re.IGNORECASE)
SLOT_LABEL_MAX = 28

_NAME = re.compile(r"\{\{[^{}]+\}\}")
_VERBATIM = re.compile(r"\[[^\]]+\]")
_COMMENT = re.compile(r"^\s*#")

Span = Tuple[int, int]


def _valid_slot_inner(inner: str) -> bool:
    """Whether the text inside `<...>` is a valid slot (after trimming outer spaces)."""
    trimmed = inner.strip()
    if len(trimmed) < 2 or trimmed.startswith("/"):
        return False
    if not any(c.isalpha() for c in trimmed):
        return False
    if _BARE_MATH_RE.match(trimmed):
        return False
    return True


def parse_slot_inner(inner: str) -> Tuple[str, str]:
    """Trim `<...>` interior and split an optional `label: words` prefix.

    When a short prefix (1..28 chars before the first `:`) is followed by >= 2 chars of words
    (and the colon is not inside digits like `10:30` or `16:9`), returns `(label, words)`.
    Otherwise returns `("", trimmed)`.
    """
    trimmed = inner.strip()
    colon = trimmed.find(":")
    if 0 < colon <= SLOT_LABEL_MAX:
        digit_colon = trimmed[colon - 1].isdigit() and colon + 1 < len(trimmed) and trimmed[colon + 1].isdigit()
        if not digit_colon:
            label = trimmed[:colon].strip()
            rest = trimmed[colon + 1:].strip()
            if label and len(rest) >= 2:
                return label, rest
    return "", trimmed


def is_comment(line: str) -> bool:
    return bool(_COMMENT.match(line))


def _list_spans(line: str, skip: List[Span]) -> List[Span]:
    """{...} groups with a | at their own depth (nested lists are one list), outside {{names}}."""
    out: List[Span] = []
    i = 0
    while i < len(line):
        if any(a <= i < b for a, b in skip):
            i += 1
            continue
        if line[i] == "{":
            start, depth, has_pipe = i, 1, False
            i += 1
            while i < len(line) and depth > 0:
                c = line[i]
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                elif c == "|" and depth == 1:
                    has_pipe = True
                i += 1
            if depth == 0 and has_pipe:
                out.append((start, i))
        else:
            i += 1
    return out


def _line_marks(line: str) -> Tuple[List[Span], List[Span], List[Span]]:
    """A non-comment line's slots, lists and {{names}}, in line offsets."""
    names = [m.span() for m in _NAME.finditer(line)]
    lists = _list_spans(line, names)
    skip = (
        names
        + lists
        + [m.span() for m in _VERBATIM.finditer(line)]
        + [m.span() for m in REFERENCE_RE.finditer(line)]
        + [m.span() for m in TECH_TAG_RE.finditer(line)]
    )
    slots = [
        m.span()
        for m in SLOT_RE.finditer(line)
        if _valid_slot_inner(m.group(1)) and not any(a <= m.start() < b for a, b in skip)
    ]
    return slots, lists, names


def _lines(text: str):
    at = 0
    for n, line in enumerate(text.split("\n"), 1):
        yield n, at, line
        at += len(line) + 1


def find_slots(text: str) -> List[Span]:
    """Every slot's span in the text, brackets included."""
    out: List[Span] = []
    for _, at, line in _lines(text):
        if not is_comment(line):
            out += [(at + a, at + b) for a, b in _line_marks(line)[0]]
    return out


def unwrap_slots(text: str) -> str:
    """Each <words> (or <label: words>) as its trimmed words: what a slot means where nothing varies it."""
    for a, b in reversed(find_slots(text)):
        _, words = parse_slot_inner(text[a + 1:b - 1])
        text = text[:a] + words + text[b:]
    return text


@dataclass
class Segment:
    kind: str                  # text, slot, list, comment
    text: str                  # as it stands in the prompt
    span: Span
    line: int                  # 1-based
    words: str = ""            # slot: the trimmed words inside the brackets (label stripped)
    label: str = ""            # slot: optional user-given label from <label: words>
    items: List[str] = field(default_factory=list)  # list: its items


@dataclass
class Parsed:
    prompt: str
    segments: List[Segment]

    def slots(self) -> List[Segment]:
        return [s for s in self.segments if s.kind == "slot"]

    def lists(self) -> List[Segment]:
        return [s for s in self.segments if s.kind == "list"]

    def varies(self) -> bool:
        return any(s.kind in ("slot", "list") for s in self.segments)


def _items(group: str) -> List[str]:
    inner, depth, items, cur = group[1:-1], 0, [], ""
    for c in inner:
        if c == "|" and depth == 0:
            items.append(cur.strip())
            cur = ""
            continue
        depth += c == "{"
        depth -= c == "}"
        cur += c
    items.append(cur.strip())
    return items


def parse(prompt: str) -> Parsed:
    """The prompt cut into ordered text, slot, list and comment segments. Run on the prompt
    after expand_named_lists and mask_exact. A comment segment is its line without the
    newline; the newline belongs to the text after it."""
    segments: List[Segment] = []

    def text(a: int, b: int, n: int):
        if b <= a:
            return
        last = segments[-1] if segments else None
        if last and last.kind == "text" and last.span[1] == a:
            last.text += prompt[a:b]
            last.span = (last.span[0], b)
        else:
            segments.append(Segment("text", prompt[a:b], (a, b), n))

    for n, at, line in _lines(prompt):
        if n > 1:
            text(at - 1, at, n - 1)
        if is_comment(line):
            segments.append(Segment("comment", line, (at, at + len(line)), n))
            continue
        slots, lists, _ = _line_marks(line)
        marks = sorted([("slot", s) for s in slots] + [("list", s) for s in lists], key=lambda m: m[1][0])
        pos = 0
        for kind, (a, b) in marks:
            text(at + pos, at + a, n)
            seg = Segment(kind, line[a:b], (at + a, at + b), n)
            if kind == "slot":
                seg.label, seg.words = parse_slot_inner(line[a + 1:b - 1])
            else:
                seg.items = _items(line[a:b])
            segments.append(seg)
            pos = b
        text(at + pos, at + len(line), n)
    return Parsed(prompt, segments)


# --------------------------------------------------------------------------- composing an entry

def slot_ids(parsed: Parsed) -> List[str]:
    """Each slot's id: its words slugged, the second slot with the same words `_2`. Only an
    identifier: nothing decides anything by it."""
    used = {f"list{i}" for i in range(1, len(parsed.lists()) + 1)}
    out: List[str] = []
    for s in parsed.slots():
        # ASCII and starting with a letter: whose detail a pick is, is read from its id (fill.person_of).
        base = re.sub(r"[^a-z0-9]+", "_", s.words.lower()).strip("_") or "slot"
        if not base[0].isalpha():
            base = f"slot_{base}"
        cid, k = base, 1
        while cid in used:
            k += 1
            cid = f"{base}_{k}"
        used.add(cid)
        out.append(cid)
    return out



def _segment(seg: Segment) -> Dict[str, Any]:
    out: Dict[str, Any] = {"kind": seg.kind, "text": seg.text, "span": list(seg.span), "line": seg.line}
    if seg.kind == "slot":
        out["words"] = seg.words
        if seg.label:
            out["label"] = seg.label
    if seg.kind == "list":
        out["items"] = list(seg.items)
    return out


def compose(parsed: Parsed, readings: Dict[int, Dict[str, Any]], labels: Optional[Dict[int, str]] = None
            ) -> Dict[str, Any]:
    """What a prompt draws from, from its parse and whichever readings are ready (slot number ->
    reading as reader.check_slot gives it; list number -> label). A slot with no reading yet,
    or one read as written, stands as its words. Each slot is one choice, its value a variant
    of its words (variant_pools.py); each user list a pick of its items. Plain data; no model,
    no store."""
    from prompt_programs.fill import template_text
    from prompt_programs.seeding import ReadingError, plan

    ids = slot_ids(parsed)
    slots: List[Dict[str, Any]] = []
    lists: List[Dict[str, Any]] = []
    picks: List[Dict[str, Any]] = []
    choices: List[Dict[str, Any]] = []
    slot_n = list_n = 0
    for seg in parsed.segments:
        if seg.kind == "list":
            list_n += 1
            label = (labels or {}).get(list_n)
            lists.append({"id": f"list{list_n}", "n": list_n, "line": seg.line, "items": list(seg.items),
                          "label": label or "", "state": "ready" if label is not None else "reading"})
            picks.append({"id": f"list{list_n}", "kind": "pick", "label": label or f"List {list_n}", "phase": 1,
                          "source": "list", "items": list(seg.items), "line": seg.line})
            choices.append({"id": f"list{list_n}", "kind": "pick", "label": label or f"List {list_n}",
                            "source": "list", "line": seg.line, "options": list(seg.items)})
            continue
        if seg.kind != "slot":
            continue
        slot_n += 1
        cid = ids[slot_n - 1]
        default_label = seg.label or seg.words
        info: Dict[str, Any] = {"id": cid, "n": slot_n, "words": seg.words, "span": list(seg.span), "line": seg.line,
                                "kind": "free", "label": default_label, "details": [], "state": "reading"}
        slots.append(info)
        choices.append({"id": cid, "kind": "variants", "label": default_label, "slot": cid})
        r = readings.get(slot_n)
        if r is None:
            continue
        info["state"] = "ready"
        if r.get("degraded"):
            info["degraded"] = True   # its reading couldn't be used: the words stand as typed
            continue
        try:
            plan(r, seg.words)
        except ReadingError:
            info["degraded"] = True
            continue
        info.update(kind=r["kind"], label=seg.label or str(r.get("label") or seg.words), lead=str(r.get("lead") or ""),
                    category=str(r.get("category") or ""))
        if r.get("names") == "one":
            info["one"] = True   # one specific thing: shown in different ways, never swapped for another
        if r.get("brief"):
            info["brief"] = True   # the user's description of what to write there: none of its words kept
        if r.get("kind_of"):
            info["kind_of"] = str(r["kind_of"])   # a named thing the user chose to vary: other members of this kind
        if r.get("mode"):
            info["mode"] = r["mode"]   # the user chose how it varies: its pool is its own
        stated = ((r.get(r["kind"]) or {}) if isinstance(r.get(r["kind"]), dict) else {}).get("stated")
        if stated:
            info["stated"] = dict(stated)
        choices[-1]["label"] = info["label"]
    entry = {"prompt": parsed.prompt, "mode": "prose", "segments": [_segment(s) for s in parsed.segments],
             "slots": slots, "lists": lists, "picks": picks, "choices": choices}
    entry["template"] = template_text(entry)
    return entry


# --------------------------------------------------------------------------- prepared, at once

SLOTS_VERSION = "slots-3"   # slots-3: a slot is one choice, drawn from a pool of variants of its words

# Background work, by (store, cache key): a part's reading, and a prompt's settling (narrowing
# with the model once a reading lands, then starting its option pools). Never started twice.
_reads: Dict[Tuple[str, str], Any] = {}
_scope_reads: Dict[Tuple[str, str], Dict[Tuple[str, str], Any]] = {}
_scope_read_session: Dict[Tuple[str, str], Optional[str]] = {}
_scope_prepare_seq: Dict[Tuple[str, str], int] = {}
_scope_latest_key: Dict[Tuple[str, str], str] = {}
_scope_latest_session: Dict[Tuple[str, str], Optional[str]] = {}
_waiters: Dict[Tuple[str, str], Dict[str, "_Prompt"]] = {}
_settling: Dict[Tuple[str, str], Any] = {}
_role_tasks: Dict[Tuple[str, str, str, str, int], Any] = {}
_again: set = set()
# A part whose last reading couldn't be used or whose call failed, and why: it stands as
# written until a prepare that starts work reads it again. Never cached on disk.
_failed: Dict[Tuple[str, str], str] = {}
# A part the edit check said an edit changed: read again, not checked again.
_changed: set = set()
# A part read again because an edit elsewhere in the prompt changed its scene: the mark its
# new reading's pool is keyed by (reader.scene_mark), until that reading is kept with it.
_scenes: Dict[Tuple[str, str], str] = {}


def _scope_bucket_key(scope_key: Optional[str], profile_id: Optional[str]) -> Optional[Tuple[str, str]]:
    if not scope_key:
        return None
    from prompt_programs import session
    cleaned = session.normalize_scope_key(scope_key)
    if not cleaned:
        return None
    return (session._profile(profile_id), cleaned)


def _register_scope_read(p: "_Prompt", flight: Tuple[str, str], task: Any) -> None:
    skey = _scope_bucket_key(p.scope_key, p.profile_id)
    if skey is None:
        return
    bucket = _scope_reads.setdefault(skey, {})
    bucket[flight] = task
    _scope_read_session[flight] = p.session_id

    def _cleanup(t: Any, sk: Tuple[str, str] = skey, fl: Tuple[str, str] = flight) -> None:
        b = _scope_reads.get(sk)
        if b and b.get(fl) is t:
            b.pop(fl, None)
            _scope_read_session.pop(fl, None)
            if not b:
                _scope_reads.pop(sk, None)

    task.add_done_callback(_cleanup)


def _flight_matches_session(flight: Tuple[str, str], session_id: str) -> bool:
    recorded = _scope_read_session.get(flight)
    if recorded is not None:
        return recorded == session_id
    return isinstance(flight[0], str) and flight[0].endswith(f"|{session_id}")


def cancel_scope(
    scope_key: Optional[str],
    profile_id: Optional[str] = None,
    *,
    keep_flights: Optional[set] = None,
    retired_session_id: Optional[str] = None,
) -> int:
    """Cancel in-flight slot reads/checks for a tab scope, optionally sparing ``keep_flights``
    or restricting cancellation to flights owned by ``retired_session_id``."""
    skey = _scope_bucket_key(scope_key, profile_id)
    if skey is None:
        return 0
    if retired_session_id is not None:
        if _scope_latest_session.get(skey) == retired_session_id:
            _scope_latest_key.pop(skey, None)
            _scope_latest_session.pop(skey, None)
    elif keep_flights is None:
        _scope_latest_key.pop(skey, None)
        _scope_latest_session.pop(skey, None)
        _scope_prepare_seq[skey] = _scope_prepare_seq.get(skey, 0) + 1
    bucket = _scope_reads.get(skey)
    if not bucket:
        return 0
    keep = set(keep_flights or ())
    if retired_session_id is not None:
        for fl in bucket:
            if not _flight_matches_session(fl, retired_session_id):
                keep.add(fl)
    kept_tasks = {t for fl, t in bucket.items() if fl in keep and not t.done()}
    canceled_tasks: set = set()
    for fl, task in list(bucket.items()):
        if fl in keep:
            continue
        bucket.pop(fl, None)
        _scope_read_session.pop(fl, None)
        if _reads.get(fl) is task:
            _reads.pop(fl, None)
        _waiters.pop(fl, None)
        if task not in kept_tasks and task not in canceled_tasks and not task.done():
            task.cancel()
            canceled_tasks.add(task)
    if not bucket:
        _scope_reads.pop(skey, None)
    return len(canceled_tasks)


@dataclass
class _Prompt:
    typed: str
    parsed: Parsed
    masked: str
    exact: Dict[str, str]
    key: str
    model: Optional[str]
    store: Any
    profile_id: Optional[str]
    project_id: Optional[int]
    # The prepared prompt the editor shows now (its key), whose readings stand for this prompt's
    # parts until they are checked or read.
    shown: Optional[str] = None
    # slot number -> how the user chose it to vary ("one": flesh it out; "kind": vary it)
    modes: Dict[int, str] = field(default_factory=dict)
    # What the tool's attached elements fix (elements.resolver.fluent_element_text): the variant
    # writer keeps to it, and the entry and its pools are keyed by it.
    elements: str = ""
    # Quantized variety bucket (variants.variety_bucket): keys the entry and its variant pools.
    variety: float = 0.55
    # Tab's Fluent session scope key: routes parent reading/ages/roles through the tab's scoped chat
    # and folds seed narrowing into the forked variant writers.
    scope_key: Optional[str] = None
    # Live Fluent scoped chat identity (changes when a tab session ends and reopens).
    session_id: Optional[str] = None
    # Stable program identity excluding tab scope and Fluent chat session, for replay compatibility.
    replay_key: str = ""
    # Session epoch & teardown generation captured immediately after live_session_id().
    session_epoch: int = 0
    session_gen: Tuple[int, int] = (0, 0)
    # Number of attached input images on the tab (classified in the unified parent turn).
    input_image_count: int = 0

    @property
    def root(self) -> str:
        if self.scope_key:
            return f"{self.store.root}|{self.scope_key}|{self.session_id or ''}"
        return str(self.store.root)

    def cache(self) -> Any:
        if self.scope_key:
            from prompt_programs import session
            return session.reader_cache(self.scope_key, profile_id=self.profile_id, session_id=self.session_id)
        from prompt_programs.narrow import NarrowCache
        return NarrowCache(self.store.root / "reader")

    def narrow_cache(self) -> Any:
        if self.scope_key:
            from prompt_programs import session
            return session.ages_cache(self.scope_key, profile_id=self.profile_id, session_id=self.session_id)
        from prompt_programs.narrow import NarrowCache
        return NarrowCache(self.store.root / "narrow")

    def ask_fn(self, op: Optional[str] = None, label: Optional[str] = None, *, isolated: bool = False) -> Any:
        from prompt_programs import program as prep
        if self.scope_key and prep.ask_model is prep._DEFAULT_ASK_MODEL:
            from prompt_programs import session
            if isolated:
                return session.forked_ask(
                    self.scope_key, profile_id=self.profile_id, session_id=self.session_id,
                    op=op, label=label, include_parent_history=False, use_message_system_prompt=True,
                )
            return session.parent_ask(
                self.scope_key, profile_id=self.profile_id, session_id=self.session_id,
                op=op, label=label,
            )
        return prep.ask_model

    def parts(self) -> List[Tuple[str, int, str]]:
        """(kind, number, cache key) of each slot and list."""
        from prompt_programs.reader import part_key
        from prompt_programs.vocab import vocabulary
        version, out, s, l = vocabulary().version, [], 0, 0
        for seg in self.parsed.segments:
            if seg.kind == "slot":
                s += 1
                out.append(("slot", s, part_key(self.parsed, seg, self.model, version, self.modes.get(s))))
            elif seg.kind == "list":
                l += 1
                out.append(("list", l, part_key(self.parsed, seg, self.model, version)))
        return out


def _elements_mark(elements: str) -> str:
    import hashlib
    return hashlib.sha256(elements.encode("utf-8")).hexdigest()[:16] if elements else ""


def _key(model: Optional[str], masked: str, exact: Dict[str, str], modes: Optional[Dict[int, str]] = None,
         elements: str = "", variety: Optional[float] = None, scope_key: Optional[str] = None,
         session_id: Optional[str] = None) -> str:
    from prompt_programs.narrow import NARROW_VERSION
    from prompt_programs.reader import READER_VERSION
    from prompt_programs.store import program_key
    from prompt_programs.variants import variety_mark
    from prompt_programs.vocab import vocabulary
    parts: Dict[str, Any] = {"v": SLOTS_VERSION, "reader": READER_VERSION, "model": model, "vocab": vocabulary().version,
                             "prompt": masked, "exact": exact, "narrow": NARROW_VERSION}
    if modes:
        parts["modes"] = {str(n): m for n, m in sorted(modes.items())}
    if elements:
        parts["elements"] = _elements_mark(elements)
    vm = variety_mark(variety)
    if vm:
        parts["variety"] = vm
    if scope_key:
        parts["scope_key"] = scope_key
    if session_id:
        parts["session_id"] = session_id
    return program_key(parts)


def _entry_modes(entry: Dict[str, Any]) -> Dict[int, str]:
    """The slot modes an entry was prepared with (stored as {"n": mode})."""
    return {int(n): str(m) for n, m in (entry.get("modes") or {}).items() if str(n).isdigit()}


def slot_modes(parsed: Parsed, modes: Optional[Dict[str, str]]) -> Dict[int, str]:
    """{slot id: "one" | "kind"} (the user's choice of how a slot varies) as slot number -> mode,
    for the slots this prompt has."""
    from prompt_programs.reader import MODES
    if not modes:
        return {}
    ids = slot_ids(parsed)
    return {n: str(modes[sid]) for n, sid in enumerate(ids, 1) if str(modes.get(sid) or "") in MODES}


async def _read_prompt(prompt: str, profile_id: Optional[str], project_id: Optional[int],
                       shown: Optional[str] = None, modes: Optional[Dict[str, str]] = None,
                       elements: str = "", variety: Optional[float] = None,
                       scope_key: Optional[str] = None, create_session: bool = False,
                       input_image_count: int = 0) -> Optional[_Prompt]:
    """The prompt as parsed for reading, or None when nothing in it varies."""
    from prompt_pipeline import _profile_wildcards_and_segments
    from prompt_programs import program as prep, session
    from prompt_programs.variants import variety_bucket

    wildcards, segments = _profile_wildcards_and_segments(profile_id)
    source = prep.expand_named_lists(prompt, wildcards, segments).strip()
    if len(source) > prep.MAX_PROMPT_CHARS:
        raise prep.PromptTooLong(f"This prompt is too long to prepare ({len(source):,} characters with its lists "
                                 f"and segments filled in; the limit is {prep.MAX_PROMPT_CHARS:,}). Shorten it, or use Direct.")
    masked, exact = prep.mask_exact(source)
    parsed = parse(masked)
    if not parsed.varies():
        return None
    session_gen = session.scope_generation(scope_key, profile_id=profile_id) if scope_key else (0, 0)
    session_id = (
        await session.live_session_id(scope_key, profile_id=profile_id, project_id=project_id, create=create_session)
        if scope_key
        else None
    )
    session_epoch = session.scope_epoch(scope_key, profile_id=profile_id) if scope_key else 0
    model = None if (scope_key and session.scope_generation(scope_key, profile_id=profile_id) != session_gen) else await prep.model_fingerprint(project_id)
    by_n = slot_modes(parsed, modes)
    v_bucket = variety_bucket(variety)
    stable_key = _key(model, masked, exact, by_n, elements, v_bucket)
    cache_key = (
        _key(model, masked, exact, by_n, elements, v_bucket, scope_key, session_id)
        if (scope_key or session_id)
        else stable_key
    )
    return _Prompt(prompt, parsed, masked, exact,
                   cache_key, model,
                   prep.store_for(profile_id), profile_id, project_id, shown, by_n, elements, v_bucket,
                   scope_key, session_id, stable_key, session_epoch, session_gen,
                   max(0, int(input_image_count or 0)))


_WORD = re.compile(r"\w+|\s+|[^\w\s]")


def _tokens(parsed: Parsed) -> List[Any]:
    """The prompt as tokens for matching two versions of it: each slot and list one token (its
    kind and words), the text between them words, spaces and punctuation."""
    out: List[Any] = []
    for seg in parsed.segments:
        if seg.kind in ("slot", "list"):
            out.append(("\0mark", seg.kind, seg.words if seg.kind == "slot" else seg.text))
        else:
            out += _WORD.findall(seg.text)
    return out


def match_marks(old: Parsed, new: Parsed) -> Dict[int, int]:
    """Which slot or list of `new` each one of `old` is, by place in _marked's order: the same
    words standing in the same place in the text, the edit around them aside. Structure only.
    A match that the text can't settle (one of two identical slots removed) is left out: the
    two versions are lined up from the start and from the end, and only where both agree is a
    part the same part."""
    from difflib import SequenceMatcher
    ta, tb = _tokens(old), _tokens(new)
    one = _one_changed(ta, tb)
    if one is not None:   # only one token changed (a slot's words): every other part stands where it stood
        marks = [i for i, t in enumerate(ta) if isinstance(t, tuple)]
        return {m: m for m, i in enumerate(marks) if i != one or ta[i] == tb[i]}

    def pairs(a: List[Any], b: List[Any]) -> Dict[int, int]:
        out: Dict[int, int] = {}
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag == "equal":
                out.update((i1 + k, j1 + k) for k in range(i2 - i1))
        return out
    ahead = pairs(ta, tb)
    behind = {len(ta) - 1 - i: len(tb) - 1 - j for i, j in pairs(ta[::-1], tb[::-1]).items()}
    marks_a = [i for i, t in enumerate(ta) if isinstance(t, tuple)]
    marks_b = {j: m for m, j in enumerate(i for i, t in enumerate(tb) if isinstance(t, tuple))}
    out: Dict[int, int] = {}
    for m, i in enumerate(marks_a):
        j = ahead.get(i)
        if j is not None and j == behind.get(i) and j in marks_b:
            out[m] = marks_b[j]
    return out


def _one_changed(ta: List[Any], tb: List[Any]) -> Optional[int]:
    """The one place two token lists of the same length differ, if they differ in exactly one.
    (difflib lines repeated parts up unreliably: one of four identical slots edited.)"""
    if len(ta) != len(tb):
        return None
    diff = [i for i, (a, b) in enumerate(zip(ta, tb)) if a != b]
    # a part's brackets added or taken away moves the parts after it: not this one
    return diff[0] if len(diff) == 1 and isinstance(ta[diff[0]], tuple) == isinstance(tb[diff[0]], tuple) else None


def edited_marks(old: Parsed, new: Parsed, matched: Optional[Dict[int, int]] = None) -> Dict[int, int]:
    """Which slot of `new` each slot of `old` became when only its words were edited (<man> to
    <fit man>), by place in _marked's order: the one slot in a stretch of the text the edit
    replaced, standing for the one slot there before. Parts match_marks already matched are left
    to it. Not the same part (its reading and variants were for the old words); what the user
    chose for it that isn't words (a person's age, gender, descent) carries. Structure only."""
    from difflib import SequenceMatcher
    if matched is None:
        matched = match_marks(old, new)
    ta, tb = _tokens(old), _tokens(new)
    mark_a = {i: m for m, i in enumerate(i for i, t in enumerate(ta) if isinstance(t, tuple))}
    mark_b = {j: m for m, j in enumerate(j for j, t in enumerate(tb) if isinstance(t, tuple))}
    taken = set(matched.values())
    out: Dict[int, int] = {}
    one = _one_changed(ta, tb)
    if one is not None:
        if one in mark_a and ta[one][1] == "slot" and tb[one][1] == "slot" \
                and mark_a[one] not in matched and mark_b[one] not in taken:
            out[mark_a[one]] = mark_b[one]
        return out
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if tag != "replace":
            continue
        a = [i for i in range(i1, i2) if i in mark_a]
        b = [j for j in range(j1, j2) if j in mark_b]
        if len(a) != 1 or len(b) != 1 or ta[a[0]][1] != "slot" or tb[b[0]][1] != "slot":
            continue
        m, n = mark_a[a[0]], mark_b[b[0]]
        if m not in matched and n not in taken:
            out[m] = n
    return out


def _was(p: _Prompt) -> Optional[Dict[str, Any]]:
    """For the prompt the editor shows (p.shown, when it is another prompt): which of its slots
    and lists each of this prompt's is, by id, so what the user chose and the options shown
    follow the part, not its id (two <mug>s with the first removed: the one left is `mug` now,
    and was `mug_2`)."""
    if not p.shown or p.shown == p.key:
        return None
    try:
        prev = p.store.get(p.shown)
        if not prev or not prev.get("prompt"):
            return None
        old = parse(str(prev["prompt"]))
    except Exception as e:
        log.debug(f"[slots] the shown prompt {p.shown} can't be matched: {e}")
        return None
    ids_old, ids_new = _part_ids(old), _part_ids(p.parsed)
    matched = match_marks(old, p.parsed)
    out: Dict[str, Any] = {"from": p.shown, "ids": {ids_new[j]: ids_old[i] for i, j in matched.items()}}
    edited = {ids_new[j]: ids_old[i] for i, j in edited_marks(old, p.parsed, matched).items()}
    return {**out, "edited": edited} if edited else out


def _part_ids(parsed: Parsed) -> List[str]:
    """Each slot's and list's id, in _marked's order."""
    slot_id = iter(slot_ids(parsed))
    return [next(slot_id) if kind == "slot" else f"list{n}" for kind, n, _ in _marked(parsed)]


def _worn_moved(r: Dict[str, Any], old: List[Tuple[str, int, Segment]], new: List[Tuple[str, int, Segment]],
                matched: Dict[int, int]) -> Optional[Dict[str, Any]]:
    """A reading carried into the edited prompt, each other part it names (a part question's
    answer: what a person wears, clothes_part) followed to its number there; None when such a part
    is gone, so the slot is read again rather than carried wearing nothing drawn. Any other reading
    as it is."""
    kind = r.get("kind")
    got = r.get(kind) if isinstance(r.get(kind), dict) else {}
    moved = dict(got)
    for key, worn in got.items():
        if not (isinstance(worn, dict) and set(worn) == {"n", "words"}):
            continue
        i = next((i for i, (k, n, _) in enumerate(old) if k == "slot" and n == worn.get("n")), None)
        j = matched.get(i) if i is not None else None
        if j is None or new[j][0] != "slot":
            return None
        moved[key] = {"n": new[j][1], "words": new[j][2].words}
    return {**r, kind: moved} if moved != got else r


def _earlier(p: _Prompt) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """The readings this prompt's parts had in the prompt last prepared as this one, then in the
    one the editor shows: per (kind, number), a slot's reading or a list's {"label"}, each with
    "seen", what it was read in (reader.seen_in, and for a slot the prompt its options were
    written for). A part is the same part when match_marks says so. Read by the same reader,
    model and vocabulary only; a reading that couldn't be used is never carried."""
    from prompt_programs.reader import seen_in
    out: Dict[Tuple[str, int], Dict[str, Any]] = {}
    keys = list(dict.fromkeys(k for k in (p.key, p.shown) if k))
    new = _marked(p.parsed)
    for key in keys:
        try:
            prev = p.store.get(key)
            if p.scope_key and (not prev or prev.get("session_id") != p.session_id):
                continue
            # the same reader, model and vocabulary: its key is this prompt's key for its own text
            if not prev or prev.get("key") != key or _key(p.model, str(prev.get("prompt") or ""),
                                                          prev.get("exact") or {}, _entry_modes(prev),
                                                          str(prev.get("elements") or ""),
                                                          prev.get("variety"),
                                                          prev.get("scope_key"),
                                                          prev.get("session_id")) != key:
                continue
            parsed = parse(str(prev["prompt"]))
            got = prev.get("readings") or {}
            readings = {r.get("n"): r for r in got.get("slots") or [] if isinstance(r, dict)}
            labels = {x.get("n"): x for x in got.get("lists") or [] if isinstance(x, dict)}
            written = str(prev.get("context") or "").strip() or str(prev.get("template") or "")
            matched = match_marks(parsed, p.parsed)
        except Exception as e:   # an unreadable earlier entry only means nothing is carried from it
            log.debug(f"[slots] no readings carried from {key}: {e}")
            continue
        old = _marked(parsed)
        for i, j in matched.items():
            kind, was, seg = old[i]
            now = (kind, new[j][1])
            if now in out:
                continue
            if kind == "slot":
                r = readings.get(was)
                if not isinstance(r, dict) or r.get("degraded"):
                    continue
                if not _mode_holds(r, p.modes.get(new[j][1])):
                    continue   # read for another way of varying it: read again in this one
                r = _worn_moved(r, old, new, matched)
                if r is None:
                    continue   # what they wore is gone: read again, never carried
                seen = r["seen"] if isinstance(r.get("seen"), dict) else {**seen_in(parsed, seg), "template": written}
                out[now] = {**{k: v for k, v in r.items() if k != "n"}, "seen": seen}
            else:
                x = labels.get(was)
                if not x or not str(x.get("label") or "").strip():
                    continue
                out[now] = {"label": str(x["label"]),
                            "seen": x["seen"] if isinstance(x.get("seen"), dict) else seen_in(parsed, seg)}
    return out


def _mode_holds(reading: Dict[str, Any], mode: Optional[str]) -> bool:
    """Whether a reading serves a slot the user chose `mode` for (None: the reader's own way):
    one read in the reader's own way serves a mode it already reads as, never the other way."""
    from prompt_programs.reader import mode_of
    if mode is None:
        return not reading.get("mode")
    return mode_of(reading) == mode


def _fit_lead(reading: Dict[str, Any], before: str) -> Optional[str]:
    """A kept slot's lead (the words before it that go when it is left out) as it stands exactly
    before the slot now (`before`, as reader.leads() gives it), or None when it no longer does
    and the slot must be read again: its words aren't right before it, or it had none and new
    words now are (only a reading can say whether they hang). Structure only."""
    from prompt_programs.reader import fit_lead
    lead = str(reading.get("lead") or "")
    seen = reading.get("seen") if isinstance(reading.get("seen"), dict) else {}
    if not lead.strip():
        return "" if seen.get("before") == before or not before.strip() else None
    return fit_lead(lead, before)


async def _assemble(p: _Prompt, ask: Any) -> Dict[str, Any]:
    """The prompt's entry from its parse and the readings cached, narrowed with `ask` (None:
    from the cache only, which never calls a model)."""
    from prompt_programs.reader import as_written, cached, leads, seen_in
    readings, labels = cached(p.parsed, p.model, p.cache(), p.modes)
    from_cache = set(readings)
    segs = {(kind, n): seg for kind, n, seg in _marked(p.parsed)}
    # A part read before an edit keeps its reading until it is checked or read again.
    unread = [(kind, n) for kind, n, _ in p.parts() if n not in (readings if kind == "slot" else labels)]
    earlier = _earlier(p) if unread else {}
    carried = [k for k in unread if k in earlier]
    list_seen: Dict[int, Any] = {}
    before = leads(p.parsed) if carried else {}
    for kind, n in carried:
        if kind == "slot":
            readings[n] = {**earlier[(kind, n)], "n": n}
            # its lead as it stands now; none while it is read again (_start)
            readings[n]["lead"] = _fit_lead(readings[n], before.get(n, "")) or ""
        else:
            labels[n] = earlier[(kind, n)]["label"]
            list_seen[n] = earlier[(kind, n)]["seen"]
    for kind, n, key in p.parts():
        why = _failed.get((p.root, key))
        if why is None:
            continue
        if kind == "slot" and n not in readings:
            readings[n] = as_written(n, segs[("slot", n)], why)
        elif kind == "list" and n not in labels:
            labels[n] = ""
    entry = compose(p.parsed, readings, labels)
    # Every reading says what it was read in (its line and the notes) and the prompt its options
    # were first written for, kept with it in the cache: its options are keyed by that, so an edit
    # elsewhere in the prompt, or one that leaves it as it was, writes it no new options. A
    # reading carried from before an edit, or kept through one, has its own already.
    written = str(entry.get("context") or "").strip() or str(entry.get("template") or "")
    keys = {n: key for kind, n, key in p.parts() if kind == "slot"}
    stale = False   # a reading whose scene, elsewhere in the prompt, was edited: it is checked (_start)
    for n in sorted(from_cache):
        r = readings[n]
        if r.get("degraded"):
            continue
        now = seen_in(p.parsed, segs[("slot", n)])
        seen = r.get("seen")
        if isinstance(seen, dict):
            if "rest" in seen:
                if seen["rest"] != now["rest"]:
                    stale = True
                    continue
                if "template" in seen and (p.root, keys[n]) not in _scenes:
                    continue
                scene = _scenes.get((p.root, keys[n]))
                readings[n] = {**r, "seen": {**seen, "template": seen.get("template") or written,
                                             **({"scene": scene} if scene else {})}}
            else:
                # read before the rest of the prompt was kept with it: what it stands in now is its scene
                readings[n] = {**r, "seen": {**seen, "rest": now["rest"]}}
        else:
            if (p.root, keys[n]) in _reads:
                stale = True
                continue
            scene = _scenes.get((p.root, keys[n]))
            readings[n] = {**r, "seen": {**now, "template": written, **({"scene": scene} if scene else {})}}
        try:
            p.cache().put_raw(keys[n], {k: v for k, v in readings[n].items() if k != "n"})
            _scenes.pop((p.root, keys[n]), None)
        except OSError as e:   # only means its options are keyed by this prompt again next time
            log.warning(f"[slots] keeping where part {n} of {p.key} was read failed: {e}")
    for s in entry["slots"]:
        seen = (readings.get(s["n"]) or {}).get("seen")
        if isinstance(seen, dict):
            s["seen"] = seen
    for x in entry["lists"]:
        if x["n"] in list_seen:
            x["seen"] = list_seen[x["n"]]
    if p.modes:
        entry["modes"] = {str(n): m for n, m in sorted(p.modes.items())}
    if p.elements:
        entry["elements"] = p.elements
    if p.scope_key:
        entry["scope_key"] = p.scope_key
    if p.session_id:
        entry["session_id"] = p.session_id
    from prompt_programs.variants import variety_mark
    if variety_mark(p.variety):
        entry["variety"] = p.variety
    entry.update({"key": p.key, "replay_key": p.replay_key or p.key, "version": SLOTS_VERSION, "exact": p.exact, "typed": p.typed, "model": p.model or "",
                  "readings": {"slots": [readings[n] for n in sorted(readings)],
                               "lists": [{"n": n, "label": labels[n], **({"seen": list_seen[n]} if n in list_seen else {})}
                                         for n in sorted(labels)]}})
    await _narrow(entry, p, ask)
    pending = any(s["state"] != "ready" for s in entry["slots"]) or any(l["state"] != "ready" for l in entry["lists"])
    # (a carried reading is ready, but the edit is still to be checked)
    entry["reading"] = bool(pending or carried or stale or entry.get("seeds_pending"))
    return entry


def _marked(parsed: Parsed) -> List[Tuple[str, int, Segment]]:
    out, s, l = [], 0, 0
    for seg in parsed.segments:
        if seg.kind == "slot":
            s += 1
            out.append(("slot", s, seg))
        elif seg.kind == "list":
            l += 1
            out.append(("list", l, seg))
    return out


async def _narrow(entry: Dict[str, Any], p: _Prompt, ask: Any) -> None:
    """Narrow each read slot's seed lists by its words (seeding.narrow_seeds; `ask=None`: from the
    cache only) and key its pool: by the model, its words, the line its reading was made in and
    the notes (variant_pools.pool_key), its own when the person may be under 18 or is from
    another place (places.py: the prompt's setting or the default place). A slot whose
    pool isn't written yet draws from the pool it had before an edit (`stand_in`) meanwhile."""
    from prompt_programs.narrow import NARROW_SECONDS
    from prompt_programs.seeding import narrow_seeds

    def early(seeds: Dict[str, Any], pending: List[str], ages: Any) -> None:
        # The ages are in while narrowing still runs: the slots that aren't people may show an
        # unseeded opening turn meanwhile (fluent.early_job), written for what the ages say.
        import copy
        from prompt_programs import program as prep
        look = copy.deepcopy(entry)
        look.update({"seeds": seeds, "seeds_pending": pending, "ages": ages})
        _pools(look, p)
        prep.on_prepared(look, project_id=p.project_id, profile_id=p.profile_id)
    fold = bool(p.scope_key)
    await narrow_seeds(entry, p.narrow_cache(), ask, p.project_id, seconds=NARROW_SECONDS,
                       early=early if (ask is not None and not fold) else None, fold_narrowing=fold)
    _pools(entry, p)
    _stand_ins(entry, p)


def _pools(entry: Dict[str, Any], p: _Prompt) -> None:
    """Key each read slot's pool (variant_pools.pool_key) by its minors marks too (seeding.young_marks)."""
    from prompt_programs.places import mark
    from prompt_programs.reader import seen_in
    from prompt_programs.seeding import young_marks
    from prompt_programs.variant_pools import pool_key
    segs = {n: seg for kind, n, seg in _marked(p.parsed) if kind == "slot"}
    for s in entry["slots"]:
        if s["state"] != "ready" or s.get("degraded"):
            continue
        record = (entry.get("seeds") or {}).get(s["id"], {})
        seen = s.get("seen") if isinstance(s.get("seen"), dict) else seen_in(p.parsed, segs[s["n"]])
        s["pool"] = pool_key(p.model, s["words"], str(seen.get("marked") or ""), list(seen.get("notes") or []),
                             young_marks(record), scene=str(seen.get("scene") or ""), place=mark(record.get("place")),
                             mode=str(s.get("mode") or ""), elements=_elements_mark(p.elements), variety=p.variety)


def _stand_ins(entry: Dict[str, Any], p: _Prompt) -> None:
    """A slot whose pool changed (its reading was made again after an edit) draws from the pool
    the editor's prompt had for it until its own first batch is written: the same part, by
    match_marks, in the prompt shown (p.shown) or last prepared as this one. Only a pool written
    for the same minors context stands in (MINORS_POLICY.md): one written for a possible adult never
    serves a person who may now be under 18, nor the other way, and a slot whose seeds (who may be
    under 18) aren't narrowed yet has none; the slot's words stand meanwhile. A pool written under
    another place context (places.py) does stand in while the new place's pool is written."""
    from prompt_programs.variant_pools import store_for
    try:
        store = store_for(p.profile_id)
    except Exception:
        return
    earlier: Dict[str, List[Tuple[str, Tuple[str, ...]]]] = {}   # per slot, (pool, its minors), nearest first
    one_now = {s["id"]: bool(s.get("one")) for s in entry["slots"] if s.get("state") == "ready" and not s.get("degraded")}
    for key in dict.fromkeys(k for k in (p.key, p.shown) if k):
        try:
            prev = p.store.get(key)
            if not prev or not prev.get("prompt"):
                continue
            old = parse(str(prev["prompt"]))
            ids_old, ids_new = _part_ids(old), _part_ids(p.parsed)
            from prompt_programs.seeding import young_marks
            minors = {sid: young_marks(r) for sid, r in (prev.get("seeds") or {}).items()}
            pools = {s["id"]: [(str(x), minors.get(s["id"], ())) for x in (s.get("pool"), s.get("stand_in")) if x]
                     for s in prev.get("slots") or [] if s["id"] not in (prev.get("seeds_pending") or [])}
            one_old = {s["id"]: bool(s.get("one")) for s in prev.get("slots") or []}
            for i, j in match_marks(old, p.parsed).items():
                # Never a pool of the other way of varying it: Add Detail ("one") shows no members of a kind.
                if ids_new[j] in one_now and one_old.get(ids_old[i]) != one_now[ids_new[j]]:
                    continue
                earlier.setdefault(ids_new[j], []).extend(pools.get(ids_old[i]) or [])
        except Exception as e:   # nothing to stand in: the words stand meanwhile
            log.debug(f"[slots] no stand-in pools from {key}: {e}")
    pending = set(entry.get("seeds_pending") or [])
    for s in entry["slots"]:
        if not s.get("pool") or store.has(s["pool"]) or s["id"] in pending:
            continue
        from prompt_programs.seeding import young_marks
        minor = young_marks((entry.get("seeds") or {}).get(s["id"]))
        # the pool it had (or stood in with) before, when this prompt's own entry already has the new key
        was = next((k for k, m in earlier.get(s["id"], []) if k != s["pool"] and m == minor and store.has(k)), None)
        if was:
            s["stand_in"] = was


def _working(p: _Prompt) -> bool:
    return (p.root, p.key) in _settling or any((p.root, key) in _reads for _, _, key in p.parts())


def _start(p: _Prompt, force: bool = False) -> None:
    """Read whatever of the prompt isn't read yet, each part on its own (or in one unified
    parent turn when a Fluent tab session is active), and settle the prompt once ready.
    Returns at once."""
    import asyncio
    from prompt_programs import program as prep
    from prompt_programs.reader import cached, leads, seen_in
    if p.scope_key and prep.ask_model is prep._DEFAULT_ASK_MODEL:
        _start_unified(p, force=force)
        return
    readings, labels = cached(p.parsed, p.model, p.cache(), p.modes) if not force else ({}, {})
    earlier = _earlier(p) if not force else {}
    before = leads(p.parsed)
    segs = {(kind, n): seg for kind, n, seg in _marked(p.parsed)}
    started = False
    check: List[Tuple[str, int, str, Dict[str, Any], Dict[str, Any]]] = []
    for kind, n, key in p.parts():
        flight = (p.root, key)
        if n in (readings if kind == "slot" else labels):
            if flight in _reads:
                _waiters.setdefault(flight, {})[p.key] = p
                continue
            # Read in this very line and notes, but the rest of the prompt was edited since: the
            # check says whether its scene changed (its pool is written again) or not.
            r = readings.get(n) if kind == "slot" else None
            seen = (r or {}).get("seen")
            if r is not None and not r.get("degraded") and isinstance(seen, dict) and "rest" in seen:
                now = seen_in(p.parsed, segs[(kind, n)])
                if seen["rest"] != now["rest"]:
                    if flight in _changed:
                        _read(p, kind, n, key)
                    else:
                        check.append((kind, n, key, {k: v for k, v in r.items() if k != "n"}, now))
                    started = True
            continue
        if flight in _reads:
            _waiters.setdefault(flight, {})[p.key] = p
            continue
        _failed.pop(flight, None)
        was = earlier.get((kind, n))
        if was is not None and kind == "slot":
            lead = _fit_lead(was, before.get(n, ""))
            # kept with its lead as it stands now; when that can't be said exactly, read again
            was = None if lead is None else {**was, "lead": lead}
        if was is not None and flight not in _changed:
            now = seen_in(p.parsed, segs[(kind, n)])
            rest = was["seen"].get("rest", now["rest"])   # (a reading kept before the rest was: as it stands now)
            if (was["seen"].get("marked"), list(was["seen"].get("notes") or []), rest) == (now["marked"], now["notes"],
                                                                                           now["rest"]):
                _carry(p, kind, key, was)   # read in this very line and notes: nothing to ask
            else:
                check.append((kind, n, key, was, now))
            continue
        _read(p, kind, n, key)
        started = True
    if check:
        task = asyncio.ensure_future(_check_job(p, check))
        for _, _, key, _, _ in check:
            flight = (p.root, key)
            _reads[flight] = task
            _waiters.setdefault(flight, {})[p.key] = p
            _register_scope_read(p, flight, task)
            task.add_done_callback(lambda t, k=flight: _reads.pop(k, None) if _reads.get(k) is t else None)
        started = True
    if not started and not any((p.root, key) in _reads for _, _, key in p.parts()):
        _settle(p)


def _start_unified(p: _Prompt, *, force: bool = False) -> None:
    """Parse all slots, lists, ages, input roles, and suggestions for a scoped Fluent tab in ONE parent turn."""
    import asyncio
    flights = [(p.root, key) for _, _, key in p.parts()]
    if not flights:
        _settle(p)
        return
    if (
        not force
        and all(fl in _reads for fl in flights)
        and all(getattr(_reads[fl], "_input_image_count", 0) >= p.input_image_count for fl in flights)
    ):
        for fl in flights:
            _waiters.setdefault(fl, {})[p.key] = p
            setattr(_reads[fl], "_input_image_count", p.input_image_count)
        return
    for fl in flights:
        _failed.pop(fl, None)
    task = asyncio.ensure_future(_unified_parse_job(p, flights, force=force))
    setattr(task, "_input_image_count", p.input_image_count)
    for fl in flights:
        _reads[fl] = task
        _waiters.setdefault(fl, {})[p.key] = p
        _register_scope_read(p, fl, task)
        task.add_done_callback(lambda t, k=fl: _reads.pop(k, None) if _reads.get(k) is t else None)


async def _unified_parse_job(p: _Prompt, flights: List[Tuple[str, str]], *, force: bool = False) -> None:
    import asyncio
    from prompt_programs import session as fluent_session, unified_parse

    stale = False
    try:
        if not await _is_prompt_session_live(p):
            stale = True
            return
        cur_task = asyncio.current_task()
        cur_img_count = getattr(cur_task, "_input_image_count", p.input_image_count)
        res = await unified_parse.ensure_parsed(
            p.scope_key or "",
            p.typed,
            profile_id=p.profile_id,
            project_id=p.project_id,
            session_id=p.session_id,
            model=p.model,
            modes=p.modes,
            elements=p.elements,
            input_image_count=cur_img_count,
            force=force,
            masked_override=p.masked,
        )
        rolled_sid = res.get("session_id") if isinstance(res, dict) else None
        if (
            p.scope_key
            and rolled_sid
            and rolled_sid != p.session_id
            and await fluent_session.is_session_live(p.scope_key, rolled_sid, profile_id=p.profile_id)
        ):
            old_key = p.key
            p.session_id = rolled_sid
            p.session_epoch = fluent_session.scope_epoch(p.scope_key, profile_id=p.profile_id)
            p.session_gen = fluent_session.scope_generation(p.scope_key, profile_id=p.profile_id)
            p.key = _key(p.model, p.masked, p.exact, p.modes, p.elements, p.variety, p.scope_key, rolled_sid)
            skey = _scope_bucket_key(p.scope_key, p.profile_id)
            if skey is not None and _scope_latest_key.get(skey) == old_key:
                _scope_latest_key[skey] = p.key
                _scope_latest_session[skey] = rolled_sid
        if not await _is_prompt_session_live(p):
            stale = True
            return
        cache = p.cache()
        for kind, _n, key in p.parts():
            fl = (p.root, key)
            _changed.discard(fl)
            if kind == "slot":
                hit = cache.get_raw(key)
                if isinstance(hit, dict) and hit.get("degraded"):
                    _failed[fl] = str(hit.get("reason") or "degraded")
    except fluent_session.StaleSessionError:
        stale = True
        return
    except asyncio.CancelledError:
        stale = True
        raise
    except Exception as e:
        if not await _is_prompt_session_live(p):
            stale = True
            return
        log.warning(f"[slots] unified parse for {p.key} failed: {e}")
        reason = str(e)[:200] or type(e).__name__
        for fl in flights:
            _failed[fl] = reason
    finally:
        cur_task = asyncio.current_task()
        owned: List[Tuple[str, str]] = []
        for fl in flights:
            if _reads.get(fl) is cur_task:
                _reads.pop(fl, None)
                owned.append(fl)
        if stale:
            for fl in owned:
                _waiters.pop(fl, None)
        else:
            _settle_dependents(flights, p)


def _read(p: _Prompt, kind: str, n: int, key: str) -> None:
    import asyncio
    flight = (p.root, key)
    task = asyncio.ensure_future(_read_job(p, kind, n, key))
    _reads[flight] = task
    _waiters.setdefault(flight, {})[p.key] = p
    _register_scope_read(p, flight, task)
    task.add_done_callback(lambda t, k=flight: _reads.pop(k, None) if _reads.get(k) is t else None)


def _carry(p: _Prompt, kind: str, key: str, was: Dict[str, Any]) -> None:
    """Keep a part's earlier reading as its reading here, with what it was read in."""
    p.cache().put_raw(key, was if kind == "slot" else was["label"])


async def _is_prompt_session_live(p: _Prompt) -> bool:
    if not p.scope_key or not p.session_id:
        return True
    from prompt_programs import session
    return await session.is_session_live(p.scope_key, p.session_id, profile_id=p.profile_id)


def _needs_scene_check(p: _Prompt) -> bool:
    """True when any cached non-degraded slot in ``p`` has a different ``rest`` than when it was
    read/kept and is not currently in-flight or failed."""
    from prompt_programs.reader import cached, seen_in
    readings, _ = cached(p.parsed, p.model, p.cache(), p.modes)
    segs = {(kind, n): seg for kind, n, seg in _marked(p.parsed)}
    for kind, n, key in p.parts():
        if kind != "slot":
            continue
        flight = (p.root, key)
        if flight in _reads or flight in _failed:
            continue
        r = readings.get(n)
        seen = (r or {}).get("seen")
        if r is not None and not r.get("degraded") and isinstance(seen, dict) and "rest" in seen:
            if seen["rest"] != seen_in(p.parsed, segs[(kind, n)])["rest"]:
                return True
    return False


def _settle_dependents(flights: Sequence[Tuple[str, str]], owner: _Prompt) -> None:
    """Settle the owning prompt and every other prepare waiting on the completed read flights."""
    dependents: Dict[str, _Prompt] = {owner.key: owner}
    for flight in flights:
        if flight not in _reads:
            for k, dep in (_waiters.pop(flight, None) or {}).items():
                dependents.setdefault(k, dep)
    for dep in dependents.values():
        if dep.scope_key and _has_pending_reads(dep):
            continue
        if dep.key != owner.key and not _has_pending_reads(dep) and _needs_scene_check(dep):
            dep_skey = _scope_bucket_key(dep.scope_key, dep.profile_id)
            if dep_skey is None or _scope_latest_key.get(dep_skey) == dep.key:
                _start(dep)
            continue
        _settle(dep)


async def _check_job(p: _Prompt, parts: List[Tuple[str, int, str, Dict[str, Any], Dict[str, Any]]]) -> None:
    """Ask once whether an edit changes the parts read before it. The ones it doesn't keep their
    readings, with no more calls; the others are read again, their earlier readings standing
    meanwhile. A failed check or a reply that can't be used reads them all again."""
    import asyncio
    from prompt_programs.reader import changed_parts
    items = [{"words": _words(p, kind, n), "reading": was, "before": was["seen"], "now": now}
             for kind, n, _, was, now in parts]
    try:
        changed = await changed_parts(
            items,
            ask=p.ask_fn("edit_check", f"Edit check ({len(items)} part{'s' if len(items) != 1 else ''})", isolated=True),
            project_id=p.project_id,
        )
    except asyncio.CancelledError:
        cur_task = asyncio.current_task()
        for _, _, key, _, _ in parts:
            flight = (p.root, key)
            if _reads.get(flight) is cur_task:
                _reads.pop(flight, None)
                _waiters.pop(flight, None)
        raise
    except Exception as e:   # never stops a run: they are read again
        log.warning(f"[slots] checking an edit of {p.key} failed: {e}")
        changed = None
    cur_task = asyncio.current_task()
    if not await _is_prompt_session_live(p):
        for _, _, key, _, _ in parts:
            flight = (p.root, key)
            if _reads.get(flight) is cur_task:
                _reads.pop(flight, None)
                _waiters.pop(flight, None)
        return
    from prompt_programs.reader import scene_mark
    again = set(range(1, len(parts) + 1)) if changed is None else changed
    kept = 0
    finished_flights: List[Tuple[str, str]] = []
    re_read: List[Tuple[str, int, str]] = []
    for i, (kind, n, key, was, now) in enumerate(parts, 1):
        flight = (p.root, key)
        if _reads.get(flight) is not cur_task:
            continue
        if i in again:
            # Read again for a scene edited elsewhere (or one it was already read again for):
            # its new pool is keyed by the scene it stands in now, its old one standing in meanwhile.
            if kind == "slot" and (was["seen"].get("scene") or was["seen"].get("rest", now["rest"]) != now["rest"]):
                _scenes[flight] = scene_mark(now["rest"])
            re_read.append((kind, n, key))
            continue
        try:
            # kept as read, its scene now the prompt's as it stands (what the next edit is checked against),
            # while read_rest keeps the rest it was read in so kept narrowings stay cached
            kept_seen = {**was["seen"], "rest": now["rest"],
                         "read_rest": was["seen"].get("read_rest", was["seen"].get("rest", ""))}
            _carry(p, kind, key, {**was, "seen": kept_seen} if kind == "slot" else was)
            kept += 1
        except Exception as e:
            log.warning(f"[slots] keeping a reading of {p.key} failed: {e}")
            re_read.append((kind, n, key))
            continue
        _reads.pop(flight, None)
        finished_flights.append(flight)
    log.info(f"[slots] an edit of {p.key}: {kept} part(s) keep their readings, {len(re_read)} read again"
             + (" (the check couldn't be used)" if changed is None else ""))
    for kind, n, key in re_read:
        flight = (p.root, key)
        if _reads.get(flight) is not cur_task:
            continue
        _changed.add(flight)
        _read(p, kind, n, key)
    if finished_flights:
        _settle_dependents(finished_flights, p)


def _has_pending_reads(p: _Prompt) -> bool:
    return any((p.root, key) in _reads for _, _, key in p.parts())


def _words(p: _Prompt, kind: str, n: int) -> str:
    seg = next(seg for k, m, seg in _marked(p.parsed) if (k, m) == (kind, n))
    return seg.words if kind == "slot" else seg.text


async def _read_job(p: _Prompt, kind: str, n: int, key: str) -> None:
    import asyncio
    from prompt_programs import reader
    from core.logging import get_logger
    flight = (p.root, key)
    stale = False
    try:
        if not await _is_prompt_session_live(p):
            stale = True
            return
        words = _words(p, kind, n).strip()
        preview = (words[:32] + "…") if len(words) > 32 else words
        read_op = "slot_read" if kind == "slot" else "list_read"
        read_label = f"Read {kind} #{n}: {preview}" if preview else f"Read {kind} #{n}"
        got = await reader.read_part(
            p.parsed, kind, n, ask=p.ask_fn(read_op, read_label, isolated=True), project_id=p.project_id, model=p.model,
            cache=p.cache(), mode=p.modes.get(n) if kind == "slot" else None,
        )
        if not await _is_prompt_session_live(p):
            stale = True
            return
        if (kind == "slot" and got.get("degraded")) or (kind == "list" and not got):
            _failed[flight] = str(got.get("reason") or "") if kind == "slot" else "no label"
        else:
            if kind == "slot":
                cache = p.cache()
                hit = cache.get_raw(key)
                if isinstance(hit, dict) and not hit.get("degraded"):
                    seg = next((sg for k, m, sg in _marked(p.parsed) if (k, m) == (kind, n)), None)
                    seen = hit.get("seen")
                    scene = _scenes.pop(flight, None)
                    if seg is not None and (not isinstance(seen, dict) or "rest" not in seen or scene):
                        base_seen = seen if isinstance(seen, dict) else reader.seen_in(p.parsed, seg)
                        if "rest" not in base_seen:
                            base_seen = {**base_seen, "rest": reader.seen_in(p.parsed, seg)["rest"]}
                        if scene:
                            base_seen = {**base_seen, "scene": scene}
                        try:
                            cache.put_raw(key, {**hit, "seen": base_seen})
                        except OSError:
                            pass
            _changed.discard(flight)
    except asyncio.CancelledError:
        stale = True
        raise
    except Exception as e:   # a model slip or an unreachable model never stops a run: the part stands as written
        if not await _is_prompt_session_live(p):
            stale = True
            return
        get_logger(__name__).warning(f"[slots] reading part {n} of {p.key} failed: {e}")
        _failed[flight] = str(e)[:200] or type(e).__name__
    finally:
        cur_task = asyncio.current_task()
        owns_flight = _reads.get(flight) is cur_task
        if owns_flight:
            _reads.pop(flight, None)
        if stale:
            if owns_flight:
                _waiters.pop(flight, None)
        else:
            _settle_dependents([flight], p)


def _settle(p: _Prompt) -> None:
    """Narrow the prompt with the model and start its option pools, in the background; one at a
    time per prompt, run once more when something lands meanwhile."""
    import asyncio
    flight = (p.root, p.key)
    if flight in _settling:
        _again.add(flight)
        return

    async def run() -> None:
        from prompt_programs import program as prep
        from core.logging import get_logger
        try:
            while True:
                _again.discard(flight)
                if not await _is_prompt_session_live(p):
                    return
                if not p.scope_key:
                    try:
                        # From the cache first: a slot whose narrowing is still out may show an
                        # unseeded opening turn meanwhile (fluent.early_job), before narrowing answers.
                        quick = await _assemble(p, None)
                        if quick.get("seeds_pending"):
                            prep.on_prepared(quick, project_id=p.project_id, profile_id=p.profile_id)
                    except Exception as e:
                        get_logger(__name__).debug(f"[slots] no early look at {p.key}: {e}")
                try:
                    if p.scope_key and prep.ask_model is prep._DEFAULT_ASK_MODEL:
                        entry = await _assemble(p, None)
                        if entry.get("seeds_pending"):
                            entry = await _assemble(p, p.ask_fn("ages_check", "Check subject ages"))
                    else:
                        entry = await _assemble(p, p.ask_fn("ages_check", "Check subject ages"))
                    if not await _is_prompt_session_live(p):
                        return
                    p.store.put(p.key, entry)
                    prep.on_prepared(entry, project_id=p.project_id, profile_id=p.profile_id)
                except Exception as e:
                    get_logger(__name__).warning(f"[slots] settling {p.key} failed: {e}")
                if flight not in _again:
                    return
        finally:
            _settling.pop(flight, None)

    _settling[flight] = asyncio.ensure_future(run())


async def _schedule_input_roles(
    scope_key: Optional[str],
    prompt: str,
    count: int,
    *,
    profile_id: Optional[str],
    project_id: Optional[int],
    session_id: Optional[str] = None,
    use_unified: bool = False,
    is_latest_fn: Optional[Callable[[], bool]] = None,
) -> None:
    """Determine input-image roles in the tab's Fluent parent session during prepare."""
    import asyncio
    from prompt_programs import session, unified_parse

    cleaned = session.normalize_scope_key(scope_key)
    n = max(0, int(count or 0))
    if not cleaned or n <= 0 or not str(prompt or "").strip():
        return
    if is_latest_fn and not is_latest_fn():
        return
    sid = session_id or await session.live_session_id(
        cleaned, profile_id=profile_id, project_id=project_id, create=True,
    )
    if is_latest_fn and not is_latest_fn():
        return
    if session.get_input_roles(cleaned, prompt, n, profile_id=profile_id, session_id=sid) is not None:
        return
    norm = re.sub(r"\s+", " ", str(prompt)).strip()
    key = (str(profile_id or ""), cleaned, sid, norm, n)
    if key in _role_tasks:
        setattr(_role_tasks[key], "_latest_fn", is_latest_fn)
        return

    resolved_model: Optional[str] = None
    if use_unified:
        from prompt_programs import program as prep
        resolved_model = await prep.model_fingerprint(project_id)
        if is_latest_fn and not is_latest_fn():
            return
        if session.get_input_roles(cleaned, prompt, n, profile_id=profile_id, session_id=sid) is not None:
            return
        if key in _role_tasks:
            setattr(_role_tasks[key], "_latest_fn", is_latest_fn)
            return

    async def _go() -> None:
        try:
            if not await session.is_session_live(cleaned, sid, profile_id=profile_id):
                return
            cur_task = asyncio.current_task()
            latest_cb = getattr(cur_task, "_latest_fn", is_latest_fn)
            if latest_cb and not latest_cb():
                return
            if use_unified:
                await unified_parse.ensure_parsed(
                    cleaned,
                    prompt,
                    profile_id=profile_id,
                    project_id=project_id,
                    session_id=sid,
                    model=resolved_model or None,
                    input_image_count=n,
                )
            else:
                from input_roles import read_in_session
                await read_in_session(
                    prompt=prompt,
                    count=n,
                    scope_key=cleaned,
                    profile_id=profile_id,
                    project_id=project_id,
                    session_id=sid,
                )
        except Exception as e:
            log.debug(f"[slots] parent input-role read failed: {e}")

    task = asyncio.ensure_future(_go())
    setattr(task, "_latest_fn", is_latest_fn)
    _role_tasks[key] = task
    task.add_done_callback(lambda t, k=key: _role_tasks.pop(k, None) if _role_tasks.get(k) is t else None)


def _prompt_session_live(p: _Prompt) -> bool:
    """Return True if ``p``'s scoped Fluent session has not ended or rolled over since discovery."""
    if not p.scope_key or not p.session_id:
        return True
    from prompt_programs import session
    if (
        session.is_ending(p.scope_key, profile_id=p.profile_id)
        or session.scope_epoch(p.scope_key, profile_id=p.profile_id) != p.session_epoch
        or session.scope_generation(p.scope_key, profile_id=p.profile_id) != p.session_gen
    ):
        return False
    pid = session._profile(p.profile_id)
    last = session._last_chat_id.get((pid, p.scope_key))
    if p.session_id.startswith("chat:") and last is not None and f"chat:{last}" != p.session_id:
        return False
    return True


async def prepare(prompt: str, *, profile_id: Optional[str], project_id: Optional[int] = None,
                  start: bool = True, force: bool = False, shown: Optional[str] = None,
                  modes: Optional[Dict[str, str]] = None, elements: str = "",
                  variety: Optional[float] = None, scope_key: Optional[str] = None,
                  input_image_count: int = 0, session_id: Optional[str] = None,
                  cancel_obsolete: bool = False) -> Dict[str, Any]:
    """The prompt's entry now: every slot and list from the parse, each `ready` with its reading
    or still `reading`. Never waits on a model. `start` reads what isn't read yet in the
    background (`force`: everything again); `reading` says something is still out, `working`
    that background work for it is running. `shown`: the key of the prepared prompt the editor
    shows now; a part it has (the same words, in the same order among the others) is ready with
    its reading there while an edit is checked, and only a part new to it is `reading`; `was`
    says which of its parts each of this prompt's is ({"from": shown, "ids": {id: its id there}}),
    so the editor's choices follow the part. A prompt with nothing that varies:
    {"key": None, "slots": [], "choices": []}. `modes`: {slot id: "one" | "kind"}, how the user
    chose a slot to vary (Add Detail or Add Variety), over the reader's own reading; a prompt prepared with
    modes is an entry of its own, and each such slot a reading and a pool of its own. `elements`: what
    the tool's attached elements fix (elements.resolver.fluent_element_text), for the variant writer;
    an entry and pools of its own too. `variety`: continuous 0.0-1.0 variety setting (quantized to
    coarse buckets for entry/pool keys). `scope_key`: the tool tab's Fluent session scope key.
    `input_image_count`: number of attached input images on the tab (triggers parent input-role read)."""
    from prompt_programs import program as prep, session, unified_parse

    cleaned_scope = session.normalize_scope_key(scope_key)
    img_count = max(0, int(input_image_count or 0))
    if cleaned_scope and session_id:
        if not await session.is_session_live(cleaned_scope, session_id, profile_id=profile_id):
            return {"key": None, "slots": [], "choices": []}
    manage_scope = bool((start or cancel_obsolete) and cleaned_scope)
    skey = _scope_bucket_key(cleaned_scope, profile_id) if manage_scope else None
    my_seq: Optional[int] = None
    if skey is not None:
        my_seq = _scope_prepare_seq.get(skey, 0) + 1
        _scope_prepare_seq[skey] = my_seq

    def _is_latest() -> bool:
        return skey is None or _scope_prepare_seq.get(skey) == my_seq

    p = await _read_prompt(prompt, profile_id, project_id, shown, modes, elements, variety,
                           scope_key=cleaned_scope, create_session=(start and not session_id),
                           input_image_count=img_count)
    if p is None:
        if _is_latest():
            if skey is not None:
                cancel_scope(cleaned_scope, profile_id=profile_id)
                my_seq = _scope_prepare_seq.get(skey)
            if start and cleaned_scope:
                unified_parse.sync_input_image_count(
                    cleaned_scope,
                    img_count,
                    prompt=prompt,
                    profile_id=profile_id,
                    session_id=session_id,
                )
                if img_count > 0:
                    await _schedule_input_roles(
                        cleaned_scope,
                        prompt,
                        img_count,
                        profile_id=profile_id,
                        project_id=project_id,
                        session_id=session_id,
                        use_unified=(prep.ask_model is prep._DEFAULT_ASK_MODEL),
                        is_latest_fn=_is_latest,
                    )
        return {"key": None, "slots": [], "choices": []}
    if cleaned_scope and session_id and p.session_id != session_id:
        return {"key": None, "slots": [], "choices": []}
    if not _prompt_session_live(p):
        return {"key": None, "rolled_over": True}
    entry = await _assemble(p, None)
    if not _prompt_session_live(p):
        return {"key": None, "rolled_over": True}
    # A part read as written (degraded), or whose call failed, is read again by the next prepare that starts work.
    again = any((p.root, key) in _failed for _, _, key in p.parts()) or any(
        isinstance(s, dict) and s.get("degraded") for s in (entry.get("slots") or [])
    )
    use_unified = bool(p.scope_key and prep.ask_model is prep._DEFAULT_ASK_MODEL)
    needs_roles = bool(
        use_unified
        and img_count > 0
        and session.get_input_roles(
            cleaned_scope, prompt, img_count, profile_id=profile_id, session_id=p.session_id,
        ) is None
    )
    is_latest = _is_latest()
    if (start or cancel_obsolete) and is_latest:
        if skey is not None:
            _scope_latest_key[skey] = p.key
            _scope_latest_session[skey] = p.session_id
            current_flights = {(p.root, key) for _, _, key in p.parts()}
            cancel_scope(cleaned_scope, profile_id=p.profile_id, keep_flights=current_flights)
        if start and cleaned_scope:
            unified_parse.sync_input_image_count(
                cleaned_scope,
                img_count,
                prompt=prompt,
                profile_id=profile_id,
                session_id=p.session_id,
            )
            for _, _, key in p.parts():
                fl = (p.root, key)
                if fl in _reads:
                    setattr(_reads[fl], "_input_image_count", img_count)
        if start and (entry["reading"] or again or force or needs_roles):
            _start(p, force)
    if start and is_latest:   # write the pools it has none of; `force` (an explicit retry) asks a failed write again at once
        prep.on_prepared(entry, project_id=p.project_id, profile_id=p.profile_id, retry=force)
    entry["working"] = _working(p)
    p.store.put(p.key, entry)
    if start and is_latest and cleaned_scope and img_count > 0 and not use_unified:
        await _schedule_input_roles(
            cleaned_scope,
            prompt,
            img_count,
            profile_id=profile_id,
            project_id=project_id,
            session_id=p.session_id,
            is_latest_fn=_is_latest,
        )
    was = _was(p)
    return {**entry, "was": was} if was else entry


current = prepare   # what a generation draws from: the same, never waiting


async def idle() -> None:
    """Wait for every background reading, settling, and input-role read to finish (tests, scripts)."""
    import asyncio
    while _reads or _settling or _role_tasks:
        await asyncio.gather(*list(_reads.values()), *list(_settling.values()), *list(_role_tasks.values()),
                             return_exceptions=True)


def preparing() -> bool:
    """Whether any part is being read now (background option writing gives way to it)."""
    return bool(_reads)


def raw_spans(prompt: str, entry: Dict[str, Any]) -> List[Optional[Tuple[Span, int]]]:
    """Each slot's span and line in the prompt as the user typed it (the entry's are in the
    prompt as parsed: saved wildcards filled in, exact text masked). None for every slot when
    the two don't hold the same slots (a segment inlined with slots of its own)."""
    found = find_slots(prompt)
    slots = entry.get("slots") or []
    if len(found) != len(slots) or any(parse_slot_inner(prompt[a + 1:b - 1])[1] != s.get("words") for (a, b), s in zip(found, slots)):
        return [None for _ in slots]
    return [((a, b), prompt.count("\n", 0, a) + 1) for a, b in found]


__all__ = ["Parsed", "SLOT_RE", "SLOTS_VERSION", "Segment", "TECH_TAG_RE", "cancel_scope", "compose", "current", "find_slots", "idle",
           "edited_marks", "is_comment", "match_marks", "parse", "parse_slot_inner", "prepare", "preparing", "raw_spans", "slot_ids",
           "unwrap_slots"]
