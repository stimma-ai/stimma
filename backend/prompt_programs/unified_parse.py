"""Unified single-turn Fluent template parser and incremental delta coordinator.

Replaces the legacy per-slot ``slot_read``, ``edit_check``, ``suggest_slots``,
``suggest_kind``, and ``ages_check`` fanout with a single stateful conversation on
the tab's Fluent parent agent:

- **Shared prefix-cached system prompt** (:func:`unified_system_prompt`):
  written in first/second-person coding-agent style and shared byte-for-byte
  between the parent agent and every persistent per-slot writer fork so KV /
  prompt caches hit the full ~10k-token specification + vocabulary catalog once
  per tab.
- **Turn 1 (fresh prompt)**: parses every marked ``<slot>`` and ``{a|b}`` list,
  prompt-wide and per-slot ``ages``, and editor ``suggest`` in ONE parent turn.
- **Turn 2+ (incremental edit)**: preserves monotonic stable IDs (``s1``, ``s2``,
  ``l1``, ...) via ``slots.match_marks``, shows the unified diff of the tagged
  template, and asks the agent to emit ONLY new or genuinely changed entries so
  untouched slots stay locked in with zero stochastic drift.
- **Single-flight coalescing**: concurrent ``/prepare`` and ``/suggest`` calls
  for the same ``(scope_key, prompt, modes)`` share the exact same parent turn.
- **Custom phrase "Add Variety"**: checks ``ParsedPrompt.suggest.phrases`` first
  (0 LLM calls), falling back to one quick follow-up turn on the parent.
"""
from __future__ import annotations

import asyncio
import copy
import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.logging import get_logger

log = get_logger(__name__)

UNIFIED_PARSE_TOKENS = 2600
CUSTOM_KIND_TOKENS = 80

_cached_system_prompt: Tuple[str, str] = ("", "")  # (vocab_version, prompt_text)


# --------------------------------------------------------------------------- unified coding-agent system prompt

_VOICE_REWRITES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bThe user's\b"), "My"),
    (re.compile(r"\bthe user's\b"), "my"),
    (re.compile(r"\bThe user\b"), "I"),
    (re.compile(r"\bthe user\b"), "I"),
    (re.compile(r"\bthe user chose to vary\b", re.I), "I chose to vary"),
    (re.compile(r"\bthe user wrote\b", re.I), "I wrote"),
    (re.compile(r"\bthe user keeps hidden\b", re.I), "I keep hidden"),
    (re.compile(r"\bTheir prompt\b"), "My prompt"),
    (re.compile(r"\btheir prompt\b"), "my prompt"),
    (re.compile(r"\btheir words\b"), "my words"),
    (re.compile(r"\btheir notes\b"), "my notes"),
)


def _to_first_person(text: str) -> str:
    """Normalize inherited third-person vocabulary/rule phrasing into first/second person."""
    out = text
    for pat, repl in _VOICE_REWRITES:
        out = pat.sub(repl, out)
    # Fix small subject-verb agreements produced by "The user" -> "I"
    out = re.sub(r"\bI marks\b", "I mark", out)
    out = re.sub(r"\bI marked\b", "I marked", out)
    out = re.sub(r"\bI names\b", "I name", out)
    out = re.sub(r"\bI keeps\b", "I keep", out)
    out = re.sub(r"\bI writes\b", "I write", out)
    out = re.sub(r"\bI has\b", "I have", out)
    out = re.sub(r"\bI doesn't\b", "I don't", out)
    out = re.sub(r"\bI isn't\b", "I'm not", out)
    return out


def _format_example_for_unified(intro: str, raw_reply: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Convert a legacy reader.py worked example (list slots / integer part refs) into the exact
    ``ParsedPrompt`` map + stable-ID shape used in unified sessions so the system prompt never
    contradicts itself."""
    fixed_intro = _to_first_person(intro)
    fixed_intro = re.sub(r"⟨(\d+):", r"⟨s\1:", fixed_intro)
    fixed_intro = re.sub(r"\{L(\d+):", r"{l\1:", fixed_intro)
    fixed_intro = re.sub(r"\bpart (\d+)\b", r"s\1", fixed_intro)

    out_slots: Dict[str, Any] = {}
    for item in raw_reply.get("slots") or []:
        if not isinstance(item, dict):
            continue
        n = item.get("n")
        sid = f"s{n}" if isinstance(n, int) else str(item.get("id") or "s1")
        slot_copy = copy.deepcopy(item)
        slot_copy.pop("n", None)
        kind_name = slot_copy.get("kind")
        if isinstance(kind_name, str) and isinstance(slot_copy.get(kind_name), dict):
            kobj = slot_copy[kind_name]
            for ref_key in ("clothes_part", "face_part"):
                if ref_key in kobj:
                    rv = kobj[ref_key]
                    kobj[ref_key] = f"s{rv}" if isinstance(rv, int) and rv > 0 else ""
        out_slots[sid] = slot_copy

    out_lists: Dict[str, str] = {}
    for item in raw_reply.get("lists") or []:
        if isinstance(item, dict) and isinstance(item.get("n"), int) and isinstance(item.get("label"), str):
            out_lists[f"l{item['n']}"] = item["label"]

    return fixed_intro, {"slots": out_slots, "lists": out_lists}


def _render_spec1_reader(vocab: Any) -> str:
    """Render Specification 1 (slot & list analysis + full vocabulary catalog) in Markdown."""
    from prompt_programs import reader

    kinds = vocab.ordered_kinds()
    names = [*(k.id for k in kinds), "list", "free"]
    objects = ", ".join(f'`"{x}": {{...}}`' for x in names[:-1]) + f' or `"{names[-1]}": {{...}}`'

    recognize: List[str] = []
    for k in kinds:
        recognize.append(f'- `"{k.id}"`: {_to_first_person(k.recognize[0])}')
        recognize.extend(f"- {_to_first_person(x)}" for x in k.recognize[1:])
    recognize.append(_to_first_person(reader.ENGINE_RECOGNIZE))

    sections = [_to_first_person(reader._section(k, vocab)) for k in kinds]
    no_cat = "".join(" " + k.category for k in kinds if k.category)
    one = "".join(" " + k.one for k in kinds if k.one)
    every_part = _to_first_person(
        reader.EVERY_PART.replace("{no_category}", no_cat).replace("{one}", one)
    ).replace("{Ln: ...}", "{lN: ...}")
    engine_sections = (
        _to_first_person(reader.ENGINE_SECTIONS).rstrip()
        + '\n  "free": {"about": "...", "lists": []}'
    )
    details = [
        f"### {_to_first_person(k.details_heading)}\n"
        + "\n".join(f"- `{d.name}`: {_to_first_person(d.about)}" for d in k.details.values() if d.reader)
        for k in kinds
        if k.details_heading
    ]
    examples: List[str] = []
    for k in kinds:
        for e in k.examples:
            fixed_intro, fixed_reply = _format_example_for_unified(e["intro"], e["reply"])
            reply = (
                json.dumps(fixed_reply, ensure_ascii=False, indent=e.get("indent"))
                if e.get("indent")
                else json.dumps(fixed_reply, ensure_ascii=False)
            )
            examples.append(f"{fixed_intro}\n```json\n{reply}\n```")

    blocks = [
        "## Specification 1: Slot & List Analysis (`slots` and `lists`)\n\n"
        f"For each tagged slot (`⟨sN: words⟩`), return an object under `\"slots\"[\"sN\"]` saying what it is "
        f"and how it varies. Each slot's kind-specific fields go inside a sibling nested object named after its kind: {objects}. "
        "For each tagged choice list (`{lN: a|b}`), return a concise 1–2 word label string under `\"lists\"[\"lN\"]`. "
        "When a person field references another slot (like `clothes_part` or `face_part`), reference that slot's "
        "stable ID (e.g. `\"s2\"`, or `\"\"` when none).",
        "### Slot Kinds (`kind`)\n" + "\n".join(recognize),
        "### Kind-Specific Fields\n\n" + "\n\n".join(sections),
        "### Engine Kinds (`list` and `free`)\n" + engine_sections,
        "### Fields on Every Slot\n" + every_part,
        *details,
        "### Vocabulary Catalog (`Lists`)\n```text\n" + vocab.catalog() + "\n```",
    ]
    if examples:
        blocks.append("### Worked Kind Examples (`slots` & `lists` Portion)\n\n" + "\n\n".join(examples))
    return "\n\n".join(blocks)


def _render_spec2_ages() -> str:
    from prompt_programs import ages

    return (
        "## Specification 2: Age & Minors Assessment (`ages`)\n\n"
        + _to_first_person(ages._READING_RULES)
        + "\n\n" + _to_first_person(ages.YEARS_RULES)
        + "\n\nIn `ParsedPrompt`, report:\n"
        '- `"anyone"`: `"child"`, `"teenager"`, `"adult"`, or `"none"` (youngest person pictured anywhere in my template).\n'
        '- `"slots"`: a map of each person slot\'s stable ID (e.g. `"s1"`) to `"child"`, `"teenager"`, or `"adult"`.\n'
        '- `"years"`: a map of each person slot\'s stable ID to their years, `[from, to]` or `null` (`{"s1": [24, 24], "s2": null}`).'
    )


def _render_spec3_suggest() -> str:
    return """## Specification 3: Editor Suggestions (`suggest`)

Image models fall into the same defaults whenever a prompt leaves something open (`"dog"` gives the same golden retriever every time, `"a boy"` the same face). Spot where that will happen in my template:

- `phrases`: 0 to 3 phrases already written in my template that would be most rewarding to vary from picture to picture. Copy each **exactly as written** — the shortest stretch naming the thing with its own describing words, without `"a"` or `"the"` (`"farmer"`, `"rural Vietnam"`, `"short bob"`, not `"a farmer in"`). One thing per phrase, without what it is doing. Never suggest anything already inside `<brackets>`, `{braces}`, `[EXACT_n]` tokens, `#` comment lines, or the whole prompt. For each phrase include:
  - `phrase`: exact substring from my template.
  - `way`: `"detail"` or `"any"`.
    - `"detail"` keeps my words true in every picture and makes each render a specific, fully described one of them. Use it for broad plain words (`"boy"`, `"woman"`, `"farmer"`, `"dog"`, `"fox"`, `"rural Vietnam"`, `"kitchen"`, `"old car"`) and for one specific thing to show in different ways (`"Eiffel Tower"`, `"Sherlock Holmes"`, `"Shinjuku"`). Put these first.
    - `"any"` is for a specific choice I made that could open up to others of its kind (`"short bob"` -> `"hairstyle"`, `"golden retriever"` -> `"dog"`, `"red dress"` -> `"dress"`, `"Paris"` -> `"city"`). Give at most one `"any"`, and only when a wider plain kind genuinely exists.
  - `kind`: plain singular word (1–2 words) for what kind of thing it is that could stand in its place (`"hairstyle"`, `"dog"`, `"animal"`, `"person"`, `"city"`, `"landmark"`).
  - `names`: `"one"` when it names one specific thing, else `"kind"`.
  - `label`: 1–2 plain words naming the thing for a chip (`"dog"`, `"hairstyle"`, `"jacket"`, `"Eiffel Tower"`).
- `medium`: `"photo"` when the picture should look like a photograph (default when no other medium is named); otherwise its medium in 1–3 words (`"watercolor"`, `"vector logo"`, `"anime illustration"`). Anime-style tags (`"1girl, solo"`) are `"anime illustration"` unless tags ask for a photo.
- `camera_stated`: `true` when my template already states how the photo is taken (kind of photo, film/format, framing/lens, or light); else `false`.
- `people`: every human in the picture, copied exactly as written (shortest stretch naming them; include humans inside `<brackets>` without the brackets). Never an animal or object. `[]` when none.
- `face_described`: `true` when my template already describes what any person's face looks like (features, expression, makeup); else `false`.
- `light_stated`: `true` when my template already describes the light (quality, direction, color, or source), or the picture has no light (flat logo, icon, pattern); else `false`.
- `setting_stated`: `true` when my template already states/shows where the picture takes place, or it is an isolated graphic/logo/icon/sticker/product cutout; else `false`.
- `setting_after`: when `setting_stated` is `false`, the exact words from my template right after which `"in "` and a place would read naturally (usually subject + action); `""` otherwise.
- `time_stated`: `true` when my template settles the time of day, or time of day wouldn't show (windowless indoors, studio, logo, abstract); else `false`."""


def _render_spec4_writer(vocab: Any) -> str:
    """Render Specification 4 (variant writer rules & per-kind writing rules) for slot forks."""
    from prompt_programs import variants

    kinds = vocab.ordered_kinds()
    examples = [
        _to_first_person(variants.EXAMPLES_FIRST),
        *(_to_first_person(x) for k in kinds for x in k.writer_examples),
        _to_first_person(variants.EXAMPLES_LAST),
    ]
    rules = [
        *(_to_first_person(x) for x in variants.RULES_HEAD),
        *(_to_first_person(x) for x in variants.RULES_TAIL),
        *(_to_first_person(x) for k in kinds for x in k.writer_rules),
        *(_to_first_person(x) for x in variants.MINOR_RULES),
    ]
    seed_rules = [
        *(_to_first_person(x) for k in kinds for x in k.seed_rules),
        _to_first_person(variants._CORE_SEED_RULE),
    ]
    blocks = [
        "## Specification 4: Slot Variant Writing (Forked Worker Threads)\n\n"
        "When I fork this conversation for a specific `<slot>`, you write concrete visual variants that replace **only** "
        "the `⟦marked part⟧` in my template. Everything outside the marks stays literal in my prompt, so never repeat "
        "surrounding text inside a variant.\n\n"
        "### Keeping Words & Narrowing Categories\n"
        "Every variant must include any words I ask you to keep, verbatim and in order, as part of a natural phrase. "
        "A category word (when one applies) may be replaced by a more specific kind of that thing — and usually should be "
        "when one fits — or stay as-is with concrete words of its own. Every variant must still name a true member of what "
        "my marked words name, never a neighboring or merely similar thing (`\"river\"` -> `\"braided glacial river\"`, "
        "never `\"canal\"` or `\"estuary\"`; `\"bird\"` -> `\"robin\"`, never `\"bat\"`).\n\n"
        + "\n".join(f"- {x}" for x in examples),
        "### Writing Rules\n" + "\n".join(f"- {x}" for x in rules),
        "### Per-Variant Seed Guidelines\n" + "\n".join(f"- {x}" for x in seed_rules),
        "### Streaming Output Format (`jsonl`)\n"
        "Respond immediately with no deliberation or upfront planning — begin the fenced `jsonl` block right away and generate each variant on the fly as you reach its seed. Stream one JSON object per line inside a single fenced `jsonl` block:\n"
        '1. On Turn 1 only, first line summarizing what my prompt fixes that no variant may contradict '
        '(time of day, light, weather, season, place, who and how many, framing, medium, or style): `{"fixed": "..."}`\n'
        '2. One line per variant, in numbered order: `{"n": 1, "text": "...", "idea": "..."}` '
        '(set `"idea"` to the seed ideas you used separated by `"; "`, or `""` if none).\n'
        '3. Final optional line (after the last variant), only if any assigned seed ideas or cores could not fit my prompt, copying them verbatim: `{"rejected": ["..."]}`.',
    ]
    return "\n\n".join(blocks)


def _render_spec5_input_roles() -> str:
    return """## Specification 5: Attached Input Image Roles (`input_roles`)

Only include `"input_roles"` when I tell you I attached input images to this request. You aren't shown the images — decide from my template words and image count what each input image is for:

- `"change"`: the picture the result is made from. Its scene and composition stay, and my request changes something in it (an object, color, clothing, background, text, style/medium, framing, or adding/removing something). When unclear, choose `"change"`.
- `"reference"`: the image gives something (a person/character, object, garment, pose, style, or palette) to a new picture whose scene my template describes. A request describing a whole new scene, setting, or composition makes its images `"reference"`.
- One request can mix roles (e.g., `"put the woman from image 1 into image 2"` makes image 1 `"reference"` and image 2 `"change"`).

Return one object per image in order (`1..N`):
`[{"image": 1, "role": "change | reference", "gives": "<few words: 'the picture being changed' or what it gives>"}]`."""


def unified_system_prompt() -> str:
    """Return the shared coding-agent system prompt cached across the Fluent parent and all slot forks."""
    global _cached_system_prompt
    from prompt_programs.vocab import vocabulary

    vocab = vocabulary()
    if _cached_system_prompt[0] == vocab.version and _cached_system_prompt[1]:
        return _cached_system_prompt[1]

    intro = """# Fluent Prompt-Program Workspace

You're helping me author and iterate on a **Fluent prompt program** — a structured image-prompt template I use to generate diverse concrete prompts across a batch of renders.

## How We'll Work Together in This Session

We'll use this conversation in two phases:

1. **Main thread (template analysis):** Whenever I share or update my Fluent template, you parse the whole template into a `ParsedPrompt` JSON specification covering:
   - Every marked `<slot>` and `{a|b}` list (classification, grammar/lead, constraints, vocabulary bank bindings)
   - Prompt-wide and per-slot age/minors assessment (`ages`)
   - Suggestions for phrases worth varying and optional scene additions (`suggest`)
   - Attached input image roles (`input_roles`) whenever I tell you I attached input images
   On subsequent edits, I'll show you what changed and ask you to return **only the entries that are new or genuinely affected**, so my earlier readings stay locked in without drift.
2. **Forked worker threads (slot expansion):** Once you've parsed my template, I'll fork this conversation once per `<slot>` so you can expand that specific slot into a diverse pool of concrete variants using the seed assignments I give you, while keeping all of my template and scene context from this thread.

## Fluent Template Syntax

- `<words>` — A variable **slot** that changes from render to render. In analysis turns, I'll tag slots with stable IDs in place as `⟨s1: words⟩`, `⟨s2: words⟩`, etc. Those IDs stay pinned to the same slot across edits.
- `{a|b|c}` — My own **choice list**, tagged in place with stable IDs as `{l1: a|b|c}`, `{l2: ...}`.
- `[EXACT_1]` — Placeholder for verbatim text I want kept hidden and untouched (never copy, modify, or suggest changes inside it).
- `# ...` — Comment/note lines where I write context or constraints for the whole scene. Follow them across every slot; never suggest phrases from comment lines.

Only marked `<slots>` and `{lists}` vary. Everything outside them stays literal in every render."""

    outro = """## Output Conventions

- Wrap structured payloads in a fenced `json` or `jsonl` code block as requested in each turn.
- Keep your replies crisp and faithful to the schema; no preamble or postscript is needed unless I ask."""

    text = "\n\n---\n\n".join([
        intro,
        _render_spec1_reader(vocab),
        _render_spec2_ages(),
        _render_spec3_suggest(),
        _render_spec4_writer(vocab),
        _render_spec5_input_roles(),
        outro,
    ])
    _cached_system_prompt = (vocab.version, text)
    return text


# --------------------------------------------------------------------------- JSON extraction

_FENCED_JSON = re.compile(r"```(?:json|JSON)?\s*\n(.*?)```", re.S)


def extract_json_object(reply: str) -> Optional[Dict[str, Any]]:
    """Extract a JSON object from a fenced ```json``` block or bare JSON text."""
    text = re.sub(r"<think>.*?</think>", "", str(reply or ""), flags=re.S).strip()
    if not text:
        return None
    # Prefer fenced ```json``` blocks first.
    fenced = list(_FENCED_JSON.finditer(text))
    for match in reversed(fenced):
        block = match.group(1).strip()
        try:
            got = json.loads(block)
            if isinstance(got, dict):
                return got
        except ValueError:
            pass
    # Whole string as JSON.
    try:
        got = json.loads(text)
        if isinstance(got, dict):
            return got
    except ValueError:
        pass
    # Fallback: scan balanced JSON objects.
    decoder = json.JSONDecoder()
    candidates: List[Dict[str, Any]] = []
    idx = text.find("{")
    while idx != -1:
        try:
            parsed, end = decoder.raw_decode(text, idx)
        except ValueError:
            idx = text.find("{", idx + 1)
            continue
        if isinstance(parsed, dict):
            candidates.append(parsed)
        idx = text.find("{", end)
    if not candidates:
        return None
    preferred = [c for c in candidates if any(k in c for k in ("slots", "lists", "ages", "suggest", "kind"))]
    return preferred[-1] if preferred else candidates[-1]


# --------------------------------------------------------------------------- per-session parse state

@dataclass
class ParseState:
    """In-memory state for one live Fluent parent session's incremental ParsedPrompt."""

    has_parsed: bool = False
    last_raw_prompt: str = ""
    last_masked_prompt: str = ""
    last_parsed: Any = None  # slots.Parsed
    last_tagged: str = ""
    last_modes: Dict[int, str] = field(default_factory=dict)
    # Positional 1-based slot/list index -> stable session ID ("s1", "l1", ...)
    slot_ids: Dict[int, str] = field(default_factory=dict)
    list_ids: Dict[int, str] = field(default_factory=dict)
    next_slot_seq: int = 1
    next_list_seq: int = 1
    # Stable ID -> validated reading dict (includes `seen`; part refs pinned by stable `sid`) / list label
    readings: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    list_labels: Dict[str, str] = field(default_factory=dict)
    # Stable ID -> last words/mode seen so we know what the user edited
    slot_words: Dict[str, str] = field(default_factory=dict)
    slot_modes: Dict[str, Optional[str]] = field(default_factory=dict)
    slot_wider_kinds: Dict[str, str] = field(default_factory=dict)
    list_texts: Dict[str, str] = field(default_factory=dict)
    # Prompt-wide & per-slot age readings (keyed by stable slot ID)
    ages_anyone: Optional[str] = None
    ages_slots: Dict[str, str] = field(default_factory=dict)
    ages_years: Dict[str, Optional[List[int]]] = field(default_factory=dict)   # ages.parse_years
    # Latest raw suggest dict (as returned by the model) & checked suggestions for active prompt
    raw_suggest: Dict[str, Any] = field(default_factory=dict)
    suggest_by_prompt: Dict[str, Dict[str, List[Dict[str, Any]]]] = field(default_factory=dict)
    # Custom phrase kind lookups cached per (norm_prompt, phrase_lower)
    kind_cache: Dict[Tuple[str, str], str] = field(default_factory=dict)
    # Latest known input image count on this tab (so /suggest inherits it on edits)
    last_input_image_count: int = 0
    # Pending prepare modes / image counts for queued /suggest turns waiting on parse_lock
    pending_modes: Dict[Tuple[Any, ...], Dict[int, str]] = field(default_factory=dict)
    pending_img_count: Dict[Tuple[Any, ...], int] = field(default_factory=dict)
    # Active parse state only (never a historical set, so undo re-syncs caches cleanly)
    active_prompt_key: Optional[Tuple[Any, ...]] = None
    active_modes: Dict[int, str] = field(default_factory=dict)
    # Single-flight in-flight parse tasks keyed by canonical prompt_key
    inflight: Dict[Tuple[Any, ...], asyncio.Task] = field(default_factory=dict)
    # Serialize parse turns per session so concurrent edits assign stable IDs and build deltas cleanly
    parse_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _marked_parts(parsed: Any) -> List[Tuple[str, int, Any]]:
    out: List[Tuple[str, int, Any]] = []
    s = 0
    l = 0
    for seg in parsed.segments:
        if seg.kind == "slot":
            s += 1
            out.append(("slot", s, seg))
        elif seg.kind == "list":
            l += 1
            out.append(("list", l, seg))
    return out


def _edited_adjacent_marks(
    old: Any,
    new: Any,
    matched: Dict[int, int],
    edited_slots: Dict[int, int],
) -> Dict[int, int]:
    """Pair edited choice lists and equal-length adjacent edited slot/list spans (e.g. ``<a1><b1>`` -> ``<a2><b2>``)."""
    from prompt_programs.slots import _one_changed, _tokens

    ta, tb = _tokens(old), _tokens(new)
    mark_a = {i: m for m, i in enumerate(i for i, t in enumerate(ta) if isinstance(t, tuple))}
    mark_b = {j: m for m, j in enumerate(j for j, t in enumerate(tb) if isinstance(t, tuple))}
    used_old = set(matched.keys()) | set(edited_slots.keys())
    used_new = set(matched.values()) | set(edited_slots.values())
    out: Dict[int, int] = {}

    one = _one_changed(ta, tb)
    if one is not None:
        if (
            one in mark_a
            and ta[one][1] == tb[one][1]
            and mark_a[one] not in used_old
            and mark_b[one] not in used_new
        ):
            out[mark_a[one]] = mark_b[one]
        return out

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if tag != "replace":
            continue
        a = [i for i in range(i1, i2) if i in mark_a]
        b = [j for j in range(j1, j2) if j in mark_b]
        if not a or len(a) != len(b):
            continue
        if not all(ta[x][1] == tb[y][1] for x, y in zip(a, b)):
            continue
        for x, y in zip(a, b):
            m, n = mark_a[x], mark_b[y]
            if m not in used_old and n not in used_new:
                out[m] = n
                used_old.add(m)
                used_new.add(n)
    return out


def _combined_mark_map(old_parsed: Any, new_parsed: Any) -> Dict[int, int]:
    """Map old mark indices -> new mark indices across exact matches, single edits, and adjacent edits."""
    from prompt_programs.slots import edited_marks, match_marks

    matched = match_marks(old_parsed, new_parsed)
    edited_slots = edited_marks(old_parsed, new_parsed, matched)
    edited_extra = _edited_adjacent_marks(old_parsed, new_parsed, matched, edited_slots)
    return {**matched, **edited_slots, **edited_extra}


def _assign_stable_ids(
    state: ParseState,
    new_parsed: Any,
    modes: Dict[int, str],
) -> Tuple[Dict[int, str], Dict[int, str], List[str], List[str], List[str]]:
    """Assign monotonic stable IDs (``s1``, ``l1``, ...) preserving prior IDs across exact matches and edits.

    Returns ``(slot_ids, list_ids, new_ids, edited_ids, mode_changed_ids)``.
    """
    new_marks = _marked_parts(new_parsed)
    old_to_new_mark: Dict[int, int] = {}
    if state.last_parsed is not None:
        old_marks = _marked_parts(state.last_parsed)
        combined = _combined_mark_map(state.last_parsed, new_parsed)
        # combined maps old mark index -> new mark index
        old_to_new_mark = {j: i for i, j in combined.items()}
    else:
        old_marks = []

    slot_ids: Dict[int, str] = {}
    list_ids: Dict[int, str] = {}
    new_ids: List[str] = []
    edited_ids: List[str] = []
    mode_changed_ids: List[str] = []
    used_ids: set = set()

    for j, (kind, n, seg) in enumerate(new_marks):
        reused: Optional[str] = None
        if j in old_to_new_mark:
            old_idx = old_to_new_mark[j]
            if 0 <= old_idx < len(old_marks):
                old_kind, old_n, _old_seg = old_marks[old_idx]
                if old_kind == kind:
                    cand = state.slot_ids.get(old_n) if kind == "slot" else state.list_ids.get(old_n)
                    if cand and cand not in used_ids:
                        reused = cand
        if reused:
            sid = reused
            used_ids.add(sid)
            if kind == "slot":
                prev_words = state.slot_words.get(sid, _old_seg.words)
                if prev_words != seg.words:
                    edited_ids.append(sid)
                if state.slot_modes.get(sid) != modes.get(n):
                    mode_changed_ids.append(sid)
            else:
                prev_text = state.list_texts.get(sid, _old_seg.text)
                if prev_text != seg.text:
                    edited_ids.append(sid)
        else:
            if kind == "slot":
                sid = f"s{state.next_slot_seq}"
                state.next_slot_seq += 1
            else:
                sid = f"l{state.next_list_seq}"
                state.next_list_seq += 1
            used_ids.add(sid)
            new_ids.append(sid)
        if kind == "slot":
            slot_ids[n] = sid
        else:
            list_ids[n] = sid

    return slot_ids, list_ids, new_ids, edited_ids, mode_changed_ids


def _inherited_modes(state: ParseState, new_parsed: Any) -> Dict[int, str]:
    """Map prior session slot modes onto ``new_parsed`` for ``for_suggest`` calls that don't receive choices."""
    if not state.has_parsed or state.last_parsed is None or not state.slot_modes:
        return {}
    old_marks = _marked_parts(state.last_parsed)
    new_marks = _marked_parts(new_parsed)
    combined = _combined_mark_map(state.last_parsed, new_parsed)
    out: Dict[int, str] = {}
    for old_idx, new_idx in combined.items():
        if 0 <= old_idx < len(old_marks) and 0 <= new_idx < len(new_marks):
            old_kind, old_n, _ = old_marks[old_idx]
            new_kind, new_n, _ = new_marks[new_idx]
            if old_kind == "slot" and new_kind == "slot":
                sid = state.slot_ids.get(old_n)
                mode = state.slot_modes.get(sid) if sid else None
                if mode in ("one", "kind"):
                    out[new_n] = mode
    return out


def render_tagged(parsed: Any, slot_ids: Dict[int, str], list_ids: Dict[int, str]) -> str:
    """Render ``parsed`` with stable part IDs in place: ``⟨s1: words⟩`` and ``{l1: a|b}``."""
    by_seg_id: Dict[int, Tuple[str, str]] = {}
    for kind, n, seg in _marked_parts(parsed):
        sid = slot_ids[n] if kind == "slot" else list_ids[n]
        by_seg_id[id(seg)] = (kind, sid)
    out: List[str] = []
    for seg in parsed.segments:
        hit = by_seg_id.get(id(seg))
        if hit is None:
            out.append(seg.text)
        elif hit[0] == "slot":
            out.append(f"⟨{hit[1]}: {seg.words}⟩")
        else:
            out.append(f"{{{hit[1]}: {seg.text[1:]}")
    return "".join(out)


# --------------------------------------------------------------------------- prompt builders (Drafts B, C, D)

def _mode_notes(slot_ids: Dict[int, str], modes: Dict[int, str], parsed: Any) -> str:
    if not modes:
        return ""
    segs = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "slot"}
    lines: List[str] = []
    for n, mode in sorted(modes.items()):
        sid = slot_ids.get(n)
        seg = segs.get(n)
        if not sid or seg is None or mode not in ("one", "kind"):
            continue
        if mode == "one":
            lines.append(
                f'- For `{sid}` (`{seg.words}`), I chose to **flesh it out** (`"names": "one"` — '
                "same specific thing shown in different ways)."
            )
        else:
            lines.append(
                f'- For `{sid}` (`{seg.words}`), I chose to **vary it** (`"names": "kind"` — '
                'different members of its kind; if it names one specific thing, give `"kind_of"`).'
            )
    if not lines:
        return ""
    return "\n### My Slot Mode Preferences\n" + "\n".join(lines) + "\n"


def _input_images_block(input_image_count: int) -> str:
    n = max(0, int(input_image_count or 0))
    if n <= 0:
        return ""
    listing = ", ".join(f"image {i}" for i in range(1, n + 1))
    return (
        f"### Attached Input Images\n"
        f"I attached {n} input image{'s' if n != 1 else ''} ({listing}). "
        'Also include `"input_roles"` per Specification 5 with one entry per image (`1..'
        f'{n}`): `[{{"image": 1, "role": "change | reference", "gives": "..."}}]`.'
    )


def build_initial_parse_prompt(
    masked_prompt: str,
    tagged_prompt: str,
    slot_ids: Dict[int, str],
    list_ids: Dict[int, str],
    modes: Dict[int, str],
    parsed: Any,
    elements: str = "",
    input_image_count: int = 0,
) -> str:
    """Draft B: Turn 1 fresh Fluent template parse prompt (first/second person)."""
    mode_block = _mode_notes(slot_ids, modes, parsed)
    elem_block = f"\n### Attached Elements\n```text\n{elements.strip()}\n```\n" if elements.strip() else ""
    img_block = _input_images_block(input_image_count)
    roles_field = (
        ',\n  "input_roles": [\n'
        '    { "image": 1, "role": "change | reference", "gives": "..." }\n'
        '  ]'
        if input_image_count > 0
        else ""
    )
    has_parts = bool(slot_ids or list_ids)
    if has_parts:
        schema_hint = (
            '```json\n'
            '{\n'
            '  "slots": {\n'
            '    "s1": {\n'
            '      "kind": "animal",\n'
            '      "label": "<2-3 word label>",\n'
            '      "names": "kind",\n'
            '      "category": "",\n'
            '      "lead": "a",\n'
            '      "brief": false,\n'
            '      "kind_of": "",\n'
            '      "wider_kind": "animal",\n'
            '      "animal": { "noun": "...", "vary": ["breed", "life_stage"], "type": "", "breed": "", "stated": {} }\n'
            '    },\n'
            '    "s2": {\n'
            '      "kind": "free",\n'
            '      "label": "<2-3 word label>",\n'
            '      "names": "kind",\n'
            '      "category": "<exact replaceable category word(s) from the slot, or empty>",\n'
            '      "lead": " in",\n'
            '      "brief": false,\n'
            '      "kind_of": "",\n'
            '      "wider_kind": "",\n'
            '      "free": { "about": "<concise description>", "lists": [] }\n'
            '    }\n'
            '  },\n'
            '  "lists": {\n'
            '    "l1": "<1-2 word label>"\n'
            '  },\n'
            '  "ages": {\n'
            '    "anyone": "child | teenager | adult | none",\n'
            '    "slots": { "s1": "child | teenager | adult" },\n'
            '    "years": { "s1": "[from, to] | null" }\n'
            '  },\n'
            '  "suggest": {\n'
            '    "phrases": [\n'
            '      { "phrase": "...", "way": "detail | any", "kind": "...", "names": "kind | one", "label": "..." }\n'
            '    ],\n'
            '    "medium": "photo",\n'
            '    "camera_stated": false,\n'
            '    "people": [],\n'
            '    "face_described": false,\n'
            '    "light_stated": false,\n'
            '    "setting_stated": false,\n'
            '    "setting_after": "",\n'
            '    "time_stated": false\n'
            '  }'
            f'{roles_field}\n'
            '}\n'
            '```\n\n'
            'Key field rules (from Specification 1):\n'
            '- `"names"`: use `"kind"` for almost all slots (any generic noun, role, place, setting, activity, pose, clothing, animal, etc. — e.g. `cat`, `setting`, `activity`, `woman`, `hat`). Use `"one"` **only** for a unique named entity (e.g. `"Eiffel Tower"`, `"Sherlock Holmes"`, `"Mona Lisa"`) or if I explicitly asked to flesh it out.\n'
            '- `"category"`: for `"free"` (and other non-`person`/`animal`/`list`) slots with `"names": "kind"`, copy the replaceable category word(s) from inside the slot verbatim (e.g. `"setting"` for `⟨setting⟩`, `"activity"` for `⟨activity⟩`, `"clothing"` for `⟨clothing slightly open⟩`). Leaving `"category": ""` forces every variant to keep those words literally! Leave `"category": ""` for `animal`, `list`, or `"names": "one"`. For `person`, leave it `""` too (every word of `elderly African man`, `young woman`, `chef` stays), except a word that names no more than someone: `"person"` in `⟨person⟩` or `⟨young person⟩`, `"someone"` in `⟨someone⟩`.\n'
            '- `"lead"`: per Specification 1, only hanging joining words, articles, or punctuation right before the slot that would be left dangling if the slot were omitted (e.g. `"a"`, `" in"`, `" with a"`, `","`); never content words; `""` when nothing would hang.\n'
            '- `"suggest.phrases"`: ONLY exact substrings currently outside `<slots>`/`{lists}`; return `[]` if nothing outside slots needs varying.\n\n'
            'Every slot must include its matching sibling nested object named after its `"kind"` (`"person"`, `"animal"`, `"camera"`, `"light"`, `"list"`, or `"free"`) using exact Specification 1 keys:\n'
            '- `"kind": "person"` -> `"person": {"noun": "<exact word from the slot naming the person>", "vary": ["..."], "presentation": "", "stated": {}, ...}`\n'
            '- `"kind": "animal"` -> `"animal": {"noun": "<exact word from the slot naming the animal>", "vary": ["breed", "life_stage"] or ["life_stage"], "type": "", "breed": "<breed list id from Vocabulary Catalog or empty>", "stated": {}}` (if `"breed"` is empty `""`, include `"life_stage"` in `"vary"`; use `"species"` in `"vary"` ONLY for broad words like `"pet"`/`"animal"`/`"bird"`, and set `"type"`; for a specific animal like `"dog"`, `"cat"`, `"frog"`, `"tiger"`, NEVER include `"species"` in `"vary"`!)\n'
            '- `"kind": "list"` -> `"list": {"list": "<exact catalog id>", "about": "...", "presentation": ""}`\n'
            '- `"kind": "free"` -> `"free": {"about": "<concise description>", "lists": ["<optional catalog ids>"]}`'
        )
    else:
        schema_hint = (
            'My template has no `<slots>` or `{lists}` yet, so return `"slots": {}` and `"lists": {}`, '
            'along with `"ages"` and `"suggest"`:\n'
            '```json\n'
            '{\n'
            '  "slots": {},\n'
            '  "lists": {},\n'
            '  "ages": { "anyone": "child | teenager | adult | none", "slots": {} },\n'
            '  "suggest": {\n'
            '    "phrases": [\n'
            '      { "phrase": "...", "way": "detail | any", "kind": "...", "names": "kind | one", "label": "..." }\n'
            '    ],\n'
            '    "medium": "photo",\n'
            '    "camera_stated": false,\n'
            '    "people": [],\n'
            '    "face_described": false,\n'
            '    "light_stated": false,\n'
            '    "setting_stated": false,\n'
            '    "setting_after": "",\n'
            '    "time_stated": false\n'
            '  }'
            f'{roles_field}\n'
            '}\n'
            '```'
        )

    parts = [
        "Please analyze my Fluent prompt template and produce its `ParsedPrompt` JSON specification "
        "so I can work with its slots and suggestions.",
        f"### My Template\n```text\n{masked_prompt}\n```",
    ]
    if has_parts:
        parts.append(f"### Tagged Parts\n```text\n{tagged_prompt}\n```")
    if mode_block:
        parts.append(mode_block.strip())
    if elem_block:
        parts.append(elem_block.strip())
    if img_block:
        parts.append(img_block)
    parts.append(
        "### Required Output Schema\n"
        "Please return a single fenced `json` block keyed by each part's stable ID:\n\n"
        + schema_hint
    )
    return "\n\n".join(parts)


def build_delta_parse_prompt(
    old_tagged: str,
    new_tagged: str,
    new_ids: Sequence[str],
    edited_ids: Sequence[str],
    mode_changed_ids: Sequence[str],
    slot_ids: Dict[int, str],
    modes: Dict[int, str],
    parsed: Any,
    elements: str = "",
    broken_link_ids: Sequence[str] = (),
    input_image_count: int = 0,
    need_input_roles: bool = False,
    years_due: Sequence[str] = (),
) -> str:
    """Draft C: Turn 2+ incremental delta prompt (first/second person). `years_due`: _years_due."""
    diff_lines = list(
        difflib.unified_diff(
            old_tagged.splitlines(),
            new_tagged.splitlines(),
            fromfile="previous",
            tofile="current",
            lineterm="",
            n=2,
        )
    )
    # Strip unified-diff file headers for readability.
    body_diff = [ln for ln in diff_lines if not ln.startswith(("--- ", "+++ ", "@@ "))]
    diff_text = "\n".join(body_diff) if body_diff else "(mode or metadata update only)"

    notes: List[str] = []
    if new_ids:
        notes.append("New parts: " + ", ".join(f"`{x}`" for x in new_ids) + ".")
    if edited_ids:
        notes.append("Edited parts: " + ", ".join(f"`{x}`" for x in edited_ids) + ".")
    if mode_changed_ids:
        notes.append("Mode-changed parts: " + ", ".join(f"`{x}`" for x in mode_changed_ids) + ".")
    if broken_link_ids:
        notes.append(
            "Parts whose linked slot changed or was removed (please re-read): "
            + ", ".join(f"`{x}`" for x in broken_link_ids)
            + "."
        )
    change_summary = "\n".join(notes)

    mode_block = _mode_notes(slot_ids, modes, parsed)
    elem_block = f"\n### Attached Elements\n```text\n{elements.strip()}\n```\n" if elements.strip() else ""
    img_block = _input_images_block(input_image_count) if need_input_roles else ""

    parts = [
        "I updated my Fluent template.",
        f"### What Changed\n```diff\n{diff_text}\n```",
        f"### Current Tagged Template\n```text\n{new_tagged}\n```",
    ]
    if change_summary:
        parts.append(change_summary)
    if mode_block:
        parts.append(mode_block.strip())
    if elem_block:
        parts.append(elem_block.strip())
    if img_block:
        parts.append(img_block)
    delta_rules = (
        "Please return **only what's new or changed** in your analysis using the same fenced `json` shape:\n"
        '- In `"slots"` and `"lists"`, include entries **only** for new parts, edited parts, or existing parts '
        "whose reading genuinely changes because of this edit — omit unchanged parts so my earlier readings stay locked in.\n"
        '- Keep each slot\'s top-level fields (`"kind"`, `"label"`, `"names"`, `"category"`, `"lead"`, `"wider_kind"`) '
        'alongside its sibling nested object named after `"kind"` (e.g. `"animal": {...}` with `"life_stage"` in `"vary"` when `"breed"` is `""`, `"person": {...}`, `"list": {...}`, or `"free": {"about": "...", "lists": []}`).\n'
        '- Include `"ages"` whenever a person slot is new or edited, or what my template says of a person\'s age changed: '
        'give that slot\'s entry in both `"slots"` and `"years"`, even when it is still an adult.'
        + ("" if years_due else " Otherwise omit it.") + "\n"
        + '- Include `"suggest"` only if it needs to change; otherwise omit it.\n'
    )
    if need_input_roles:
        delta_rules += '- Include `"input_roles"` for all attached input images.\n'
    if years_due:
        due = ", ".join(f'"{x}": [from, to]' for x in years_due)
        delta_rules += (
            f'- Your reply must always contain `"ages": {{"years": {{{due}}}}}`, read fresh from my current template '
            "(I may say an age anywhere in it), even when it is the same as before and nothing else changes."
        )
    else:
        delta_rules += "- Return `{}` if nothing in the analysis needs to change."
    parts.append(delta_rules)
    return "\n\n".join(parts)


def build_custom_kind_prompt(masked_prompt: str, phrase: str) -> str:
    """Draft D: Quick parent follow-up turn for arbitrary highlighted phrase 'Add Variety'."""
    return (
        f'In my current template, I highlighted `"{phrase}"` and want to add variety to it.\n\n'
        f"### My Template\n```text\n{masked_prompt}\n```\n\n"
        f'What plain, singular category word (1–2 words) could replace `"{phrase}"` in place so each render '
        "varies across meaningfully broader members of that kind? If no wider plain word fits naturally "
        '(or the phrase is already as broad as plain words go, like `"person"`, `"animal"`, `"place"`, `"thing"`), '
        'answer `"none"`.\n\n'
        'Please return a fenced `json` block:\n```json\n{"kind": "..."}\n```'
    )


# --------------------------------------------------------------------------- validation, stable links & merging

def _part_question_keys(kind_name: Any) -> Tuple[str, ...]:
    """Return every ``q.type == 'part'`` question key declared for ``kind_name`` (e.g. clothes_part, face_part)."""
    if not isinstance(kind_name, str) or not kind_name:
        return ()
    from prompt_programs.vocab import vocabulary

    k = vocabulary().kind(kind_name)
    if k is None:
        return ()
    return tuple(q.key for q in k.questions if q.type == "part")


def _normalize_part_refs(raw: Dict[str, Any], sid_to_n: Dict[str, int]) -> Dict[str, Any]:
    """Translate stable slot ID references like ``"s2"`` in ``part`` fields to current positional numbers."""
    out = copy.deepcopy(raw)
    kind = out.get("kind")
    part_keys = _part_question_keys(kind) or ("clothes_part", "face_part")
    container = out.get(kind) if isinstance(kind, str) and isinstance(out.get(kind), dict) else out.get("person")
    if isinstance(container, dict):
        for key in part_keys:
            val = container.get(key)
            if isinstance(val, str):
                cleaned = val.strip().lower()
                if cleaned in sid_to_n:
                    container[key] = sid_to_n[cleaned]
                elif cleaned.startswith("s") and cleaned[1:].isdigit():
                    container[key] = sid_to_n.get(cleaned, val)
    return out


def _pin_part_refs(reading: Dict[str, Any], slot_ids: Dict[int, str]) -> Dict[str, Any]:
    """Convert validated positional part links ``{"n": 2, "words": ...}`` to stable-ID links ``{"sid": "s2", "words": ...}``."""
    kind = reading.get("kind")
    obj = reading.get(kind) if isinstance(kind, str) and isinstance(reading.get(kind), dict) else None
    if obj is None:
        return reading
    part_keys = set(_part_question_keys(kind))
    changed = False
    new_obj = dict(obj)
    for key, val in obj.items():
        if isinstance(val, dict) and set(val) == {"n", "words"} and (not part_keys or key in part_keys):
            target_n = val.get("n")
            target_sid = slot_ids.get(target_n) if isinstance(target_n, int) else None
            if target_sid:
                new_obj[key] = {"sid": target_sid, "words": val["words"]}
                changed = True
    return {**reading, kind: new_obj} if changed else reading


def _resolve_part_refs(
    reading: Dict[str, Any],
    sid_to_n: Dict[str, int],
    segs_by_slot_n: Dict[int, Any],
) -> Optional[Dict[str, Any]]:
    """Translate stable-ID part links ``{"sid": "s2", "words": ...}`` to current positional ``{"n": ..., "words": ...}``.

    Returns ``None`` if any linked target slot no longer exists or its words changed, so stale links
    are never written into ``reader_cache``.
    """
    kind = reading.get("kind")
    obj = reading.get(kind) if isinstance(kind, str) and isinstance(reading.get(kind), dict) else None
    if obj is None:
        return reading
    changed = False
    new_obj = dict(obj)
    for key, val in obj.items():
        if isinstance(val, dict) and set(val) == {"sid", "words"}:
            target_sid = val.get("sid")
            target_n = sid_to_n.get(target_sid) if isinstance(target_sid, str) else None
            target_seg = segs_by_slot_n.get(target_n) if target_n is not None else None
            if target_seg is None or target_seg.words != val.get("words"):
                return None
            new_obj[key] = {"n": target_n, "words": target_seg.words}
            changed = True
    return {**reading, kind: new_obj} if changed else reading


def _broken_link_sids(
    state: ParseState,
    active_sids: set,
    edited_ids: Sequence[str],
    current_prompt: str = "",
) -> List[str]:
    """Return active slot IDs whose stored reading links to a target slot that disappeared or was edited,
    or whose ``about`` description explicitly depends on a removed/edited slot's words."""
    edited_set = set(edited_ids)
    # Collect words of slots that were removed or changed (and are no longer present in the prompt).
    removed_words: List[str] = []
    prompt_lower = current_prompt.lower()
    for prev_sid, prev_words in state.slot_words.items():
        if prev_sid not in active_sids or prev_sid in edited_set:
            w = (prev_words or "").strip().lower()
            if len(w) >= 3 and (not prompt_lower or not re.search(rf"\b{re.escape(w)}\b", prompt_lower)):
                removed_words.append(w)

    broken: List[str] = []
    for s_id in sorted(active_sids):
        prev_r = state.readings.get(s_id)
        if not isinstance(prev_r, dict) or prev_r.get("degraded"):
            continue
        kind = prev_r.get("kind")
        obj = prev_r.get(kind) if isinstance(kind, str) and isinstance(prev_r.get(kind), dict) else None
        if not obj:
            continue
        hit = False
        for val in obj.values():
            if isinstance(val, dict) and set(val) == {"sid", "words"}:
                target_sid = val.get("sid")
                if target_sid not in active_sids or target_sid in edited_set:
                    hit = True
                    break
        if not hit and removed_words:
            about = str(obj.get("about") or "").lower()
            if about and any(re.search(rf"\b{re.escape(rw)}\b", about) for rw in removed_words):
                hit = True
        if hit:
            broken.append(s_id)
    return broken


def _semantic_reading(r: Dict[str, Any]) -> Dict[str, Any]:
    """Return a reading stripped of transient positional/seen metadata for stability comparison."""
    return {k: v for k, v in r.items() if k not in ("n", "seen")}


_SLOT_ENVELOPE_KEYS = frozenset({
    "kind", "label", "names", "category", "lead", "brief", "kind_of", "wider_kind", "n", "id", "context",
})


def _normalize_slot_shape(
    raw: Dict[str, Any],
    seg_words: str = "",
    *,
    allow_label_fallback: bool = False,
) -> Dict[str, Any]:
    """Repair pure structural nesting slips from local models without guessing semantics.

    Handles:
    1. Inverted nesting where a model wraps the entire slot inside its kind key
       (e.g. ``{"animal": {"kind": "animal", "label": "cat", "noun": "cat", ...}}``).
    2. Flat ``"free"`` slots that put ``"about"``/``"lists"`` at top level instead of inside
       ``"free": {...}`` (and on the final non-strict retry, falls back to ``label``/``seg_words``
       rather than degrading the slot to ``"couldn't vary this"``).
    3. Flat ``"list"`` slots that placed the catalog id directly at ``"list": "catalog.id"``.
    """
    from prompt_programs.vocab import vocabulary

    kind_names = set(vocabulary().kind_names())
    out = dict(raw)

    # 1. Unwrap inverted nesting: {"<kind>": {"kind": "<kind>", "label": ..., ...}}
    if not (isinstance(out.get("kind"), str) and out["kind"] in kind_names):
        nested_kinds = [k for k, v in out.items() if k in kind_names and isinstance(v, dict)]
        if len(nested_kinds) == 1:
            nk = nested_kinds[0]
            inner = out[nk]
            unwrapped: Dict[str, Any] = {}
            for ek in ("kind", "label", "names", "category", "lead", "brief", "kind_of", "wider_kind", "n"):
                if ek in out:
                    unwrapped[ek] = out[ek]
                elif ek in inner:
                    unwrapped[ek] = inner[ek]
            resolved_kind = unwrapped.get("kind") if isinstance(unwrapped.get("kind"), str) and unwrapped.get("kind") in kind_names else nk
            unwrapped["kind"] = resolved_kind
            if isinstance(inner.get(resolved_kind), dict):
                kind_obj = dict(inner[resolved_kind])
            else:
                kind_obj = {k: v for k, v in inner.items() if k not in _SLOT_ENVELOPE_KEYS}
            if kind_obj:
                unwrapped[resolved_kind] = kind_obj
            out = unwrapped

    kind = out.get("kind")
    # 2. Flat "free" slot missing nested "free": {"about": ..., "lists": [...]}
    if kind == "free" and not isinstance(out.get("free"), dict):
        about_raw = out.get("about") if isinstance(out.get("about"), str) else ""
        raw_lists = out.get("lists") if isinstance(out.get("lists"), list) else []
        if about_raw.strip() or raw_lists:
            out["free"] = {"about": about_raw.strip() or seg_words, "lists": raw_lists}
        elif allow_label_fallback:
            lbl_raw = out.get("label") if isinstance(out.get("label"), str) else ""
            about = lbl_raw.strip() or seg_words
            if about:
                out["free"] = {"about": about, "lists": []}
    # 3. Flat "list" slot with string catalog id at top-level "list"
    elif kind == "list" and isinstance(out.get("list"), str) and out["list"].strip():
        about_raw = out.get("about") if isinstance(out.get("about"), str) else ""
        if not about_raw.strip():
            about_raw = out.get("label") if isinstance(out.get("label"), str) else ""
        out["list"] = {
            "list": out["list"].strip(),
            "about": about_raw.strip() or seg_words,
        }

    return out


def _extract_raw_maps(
    got: Dict[str, Any],
    slot_ids: Dict[int, str],
    list_ids: Dict[int, str],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Normalize ``slots`` and ``lists`` from a model reply into ``{sid: raw_slot}`` and ``{lid: label}``."""
    sid_to_n = {sid: n for n, sid in slot_ids.items()}
    lid_to_n = {lid: n for n, lid in list_ids.items()}

    raw_slots_in = got.get("slots")
    raw_slots_map: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_slots_in, dict):
        for k, v in raw_slots_in.items():
            if not isinstance(v, dict):
                continue
            key = str(k).strip().lower()
            if key in sid_to_n:
                raw_slots_map[key] = _normalize_slot_shape(v)
            elif key.isdigit() and int(key) in slot_ids:
                raw_slots_map[slot_ids[int(key)]] = _normalize_slot_shape(v)
    elif isinstance(raw_slots_in, list):
        for item in raw_slots_in:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip().lower()
            if item_id in sid_to_n:
                raw_slots_map[item_id] = _normalize_slot_shape(item)
            elif isinstance(item.get("n"), int) and item["n"] in slot_ids:
                raw_slots_map[slot_ids[item["n"]]] = _normalize_slot_shape(item)

    raw_lists_in = got.get("lists")
    raw_lists_map: Dict[str, str] = {}
    if isinstance(raw_lists_in, dict):
        for k, v in raw_lists_in.items():
            key = str(k).strip().lower()
            if key.startswith("l") and key in lid_to_n:
                lbl = v.get("label") if isinstance(v, dict) else v
                if isinstance(lbl, str) and lbl.strip():
                    raw_lists_map[key] = lbl.strip()
            elif key.isdigit() and int(key) in list_ids:
                lbl = v.get("label") if isinstance(v, dict) else v
                if isinstance(lbl, str) and lbl.strip():
                    raw_lists_map[list_ids[int(key)]] = lbl.strip()
    elif isinstance(raw_lists_in, list):
        for item in raw_lists_in:
            if not isinstance(item, dict):
                continue
            n_val = item.get("n")
            lbl = item.get("label")
            if isinstance(n_val, int) and n_val in list_ids and isinstance(lbl, str) and lbl.strip():
                raw_lists_map[list_ids[n_val]] = lbl.strip()

    return raw_slots_map, raw_lists_map


def _parse_input_roles_field(got: Dict[str, Any], count: int) -> Optional[List[Any]]:
    """Parse ``input_roles`` (or ``images``) from a unified parse reply using ``input_roles.parse_roles``."""
    if count <= 0:
        return None
    from input_roles import parse_roles

    raw = got.get("input_roles")
    if isinstance(raw, list):
        return parse_roles(json.dumps({"images": raw}), count)
    if isinstance(raw, dict) and isinstance(raw.get("images"), list):
        return parse_roles(json.dumps(raw), count)
    if isinstance(got.get("images"), list):
        return parse_roles(json.dumps({"images": got["images"]}), count)
    return None


def _stated_age(reading: Optional[Dict[str, Any]]) -> str:
    """The words a reading says state its person's age ("24yo"); "" for none."""
    r = reading or {}
    own = r.get(r.get("kind")) if isinstance(r.get(r.get("kind")), dict) else {}
    stated = own.get("stated") if isinstance(own.get("stated"), dict) else {}
    return str(stated.get("age") or "").strip()


def _years_due(state: ParseState) -> List[str]:
    """The slots whose age the prompt says. It may say so anywhere ("a <woman>, 31 years old"), so any
    edit may change it, and each edit's turn gives their years again."""
    return [sid for sid, r in state.readings.items() if state.ages_years.get(sid) is not None or _stated_age(r)]


def _validate_delta_response(
    got: Dict[str, Any],
    parsed: Any,
    slot_ids: Dict[int, str],
    list_ids: Dict[int, str],
    modes: Dict[int, str],
    required_slot_ids: set,
    required_list_ids: set,
    is_initial: bool,
    strict: bool,
    input_image_count: int = 0,
    require_input_roles: bool = False,
    strict_slot_ids: Optional[set] = None,
    years_due: Sequence[str] = (),
    before: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[
    Dict[str, Dict[str, Any]],
    Dict[str, str],
    Optional[Dict[str, Any]],
    Optional[Dict[str, Any]],
    Optional[List[Any]],
    List[str],
]:
    """Validate a model's ParsedPrompt (full or delta) payload.

    Returns ``(validated_slots_by_sid, validated_lists_by_lid, parsed_ages, raw_suggest, parsed_roles, errors)``.
    ``years_due``: _years_due. ``before``: the readings slots left out of this reply keep.
    """
    from prompt_programs import ages as ages_mod
    from prompt_programs import reader

    segs_by_slot_n = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "slot"}
    segs_by_list_n = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "list"}
    sid_to_n = {sid: n for n, sid in slot_ids.items()}
    lid_to_n = {lid: n for n, lid in list_ids.items()}
    others = {n: seg.words for n, seg in segs_by_slot_n.items()}
    before_map = reader.leads(parsed)
    notes = reader.comment_lines(parsed)

    errors: List[str] = []
    validated_slots: Dict[str, Dict[str, Any]] = {}
    validated_lists: Dict[str, str] = {}

    raw_slots_map, raw_lists_map = _extract_raw_maps(got, slot_ids, list_ids)

    for sid, raw_slot in raw_slots_map.items():
        n = sid_to_n[sid]
        seg = segs_by_slot_n[n]
        slot_strict = strict or (strict_slot_ids is not None and sid in strict_slot_ids)
        shaped = _normalize_slot_shape(raw_slot, seg.words, allow_label_fallback=not slot_strict)
        prepared = _normalize_part_refs(shaped, sid_to_n)
        prepared["n"] = n
        try:
            checked = reader.check_slot(
                prepared,
                seg,
                before_map.get(n, ""),
                notes,
                prompt=parsed.prompt,
                strict=slot_strict,
                others=others,
                mode=modes.get(n),
            )
            validated_slots[sid] = _pin_part_refs(checked, slot_ids)
        except reader._Bad as bad:
            errors.append(f"`{sid}` ({seg.words}): {bad}")

    missing_slots = sorted(required_slot_ids - set(validated_slots.keys()))
    if missing_slots and not errors:
        errors.append("Missing required slot analysis for: " + ", ".join(f"`{x}`" for x in missing_slots))

    for lid, lbl in raw_lists_map.items():
        validated_lists[lid] = lbl
    for lid in required_list_ids:
        if lid not in validated_lists:
            # Lists degrade harmlessly to their first option if omitted, no need to fail a whole turn.
            seg = segs_by_list_n[lid_to_n[lid]]
            validated_lists[lid] = (seg.options[0] if getattr(seg, "options", None) else "choice")[:30]

    # Ages
    parsed_ages: Optional[Dict[str, Any]] = None
    raw_ages = got.get("ages")
    if isinstance(raw_ages, dict):
        anyone_raw = str(raw_ages.get("anyone") or "").strip().lower()
        anyone = anyone_raw if anyone_raw in (*ages_mod.STAGES, ages_mod.NONE) else None
        slot_ages: Dict[str, str] = {}
        raw_slot_ages = raw_ages.get("slots") if isinstance(raw_ages.get("slots"), dict) else raw_ages.get("people")
        if isinstance(raw_slot_ages, dict):
            for k, v in raw_slot_ages.items():
                stage = str(v or "").strip().lower()
                if stage not in ages_mod.STAGES:
                    continue
                key = str(k).strip().lower()
                if key in sid_to_n:
                    slot_ages[key] = stage
                elif key.isdigit() and int(key) in slot_ids:
                    slot_ages[slot_ids[int(key)]] = stage
        slot_years: Dict[str, Optional[List[int]]] = {}
        for k, span in ages_mod.parse_years(raw_ages.get("years")).items():
            key = k.strip().lower()
            if span == []:
                continue   # no answer
            if key in sid_to_n:
                slot_years[key] = span
            elif key.isdecimal() and int(key) in slot_ids:
                slot_years[slot_ids[int(key)]] = span
        parsed_ages = {"anyone": anyone, "slots": slot_ages, "years": slot_years}
    elif is_initial and strict:
        errors.append('Missing `"ages"` object (`{"anyone": ..., "slots": {...}, "years": {...}}`).')
    if strict and (parsed_ages is not None or not is_initial):
        given = (parsed_ages or {}).get("years", {})
        for sid in sorted(set(validated_slots) | (set(years_due) & set(sid_to_n))):
            said = _stated_age(validated_slots.get(sid) or (before or {}).get(sid))
            if said and not given.get(sid):
                errors.append(f'`{sid}` states an age ("{said}") but has no `"ages"` -> `"years"`: give `[from, to]`, or, if my template no longer says it, `null` and the whole `{sid}` slot again without that age.')
            elif sid in years_due and sid not in given:
                errors.append(f'Missing `"ages"` -> `"years"` for `{sid}`: give `[from, to]` as my template reads now, or `null` if it no longer says their age.')

    # Suggest
    raw_suggest: Optional[Dict[str, Any]] = None
    if isinstance(got.get("suggest"), dict):
        raw_suggest = got["suggest"]
    elif is_initial and strict:
        errors.append('Missing `"suggest"` object.')

    # Input image roles (only when input images are attached)
    parsed_roles = _parse_input_roles_field(got, input_image_count) if input_image_count > 0 else None
    if require_input_roles and input_image_count > 0 and parsed_roles is None and strict:
        errors.append(
            f'Missing or incomplete `"input_roles"` list for {input_image_count} attached input '
            f'image{"s" if input_image_count != 1 else ""} (images 1..{input_image_count}).'
        )

    return validated_slots, validated_lists, parsed_ages, raw_suggest, parsed_roles, errors


def _store_ages_in_cache(
    parsed: Any,
    slot_ids: Dict[int, str],
    resolved_readings_by_sid: Dict[str, Dict[str, Any]],
    ages_anyone: Optional[str],
    ages_slots: Dict[str, str],
    ages_years: Dict[str, Optional[List[int]]],
    ages_cache: Any,
) -> None:
    """Write validated age readings into ``ages_cache`` under the exact key ``ages.reading_batch`` reads.

    Never fabricates ``"adult"`` for a person slot whose stage was missing; incomplete batches
    are stored with ``partial=True`` so minors context is preserved while missing slots stay
    pending and retry safely.
    """
    from prompt_programs import ages as ages_mod
    from prompt_programs.seeding import _people_like, plan, reading_text
    from prompt_programs.slots import _part_ids

    if ages_cache is None:
        return
    # Compute the exact entry-shaped slot ids + reading_text that seeding.narrow_seeds uses.
    part_ids = _part_ids(parsed)
    marked = _marked_parts(parsed)
    people: Dict[str, str] = {}
    out_people: Dict[str, Optional[str]] = {}
    out_years: Dict[str, Optional[List[int]]] = {}

    entry_slots: List[Dict[str, Any]] = []
    for idx, (kind, n, seg) in enumerate(marked):
        if kind != "slot":
            continue
        sid = slot_ids[n]
        r = resolved_readings_by_sid.get(sid)
        if not r or r.get("degraded"):
            continue
        entry_id = part_ids[idx]
        entry_slots.append({"id": entry_id, "words": seg.words, "kind": r.get("kind"), "state": "ready"})
        try:
            p = plan(r, seg.words)
        except Exception:
            continue
        if _people_like(p["kind"]):
            people[entry_id] = seg.words
            stage = ages_slots.get(sid)
            out_people[entry_id] = stage if stage in ages_mod.STAGES else None
            if sid in ages_years:
                out_years[entry_id] = ages_years[sid]

    fake_entry = {"prompt": parsed.prompt, "slots": entry_slots}
    text = reading_text(fake_entry)
    anyone_stage = ages_anyone if ages_anyone in (*ages_mod.STAGES, ages_mod.NONE) else None
    has_any_answer = anyone_stage is not None or any(v is not None for v in out_people.values())
    if not has_any_answer:
        return
    partial = anyone_stage is None or any(out_people.get(eid) is None for eid in people)
    key_blob = json.dumps(
        [ages_mod.AGES_VERSION, "batch", sorted(people.items()), re.sub(r"\s+", " ", text.strip().lower())],
        ensure_ascii=False,
    )
    key = "b" + hashlib.sha256(key_blob.encode("utf-8")).hexdigest()[:31]
    payload: Dict[str, Any] = {"people": out_people, "anyone": anyone_stage, "years": out_years}
    if partial:
        payload["partial"] = True
    ages_cache.put_raw(key, payload)


def _sync_caches(
    state: ParseState,
    parsed: Any,
    raw_prompt: str,
    model: Optional[str],
    modes: Dict[int, str],
    slot_ids: Dict[int, str],
    list_ids: Dict[int, str],
    reader_cache: Any,
    ages_cache: Any,
    previous_suggest: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Populate session reader_cache, ages_cache, and suggest cache from ``state``."""
    from prompt_programs import reader, suggest as suggest_mod
    from prompt_programs.vocab import vocabulary

    vocab_ver = vocabulary().version
    key_model = model or None
    sid_to_n = {sid: n for n, sid in slot_ids.items()}
    segs_by_slot_n = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "slot"}
    resolved_by_sid: Dict[str, Dict[str, Any]] = {}

    for kind, n, seg in _marked_parts(parsed):
        if kind == "slot":
            sid = slot_ids[n]
            r = state.readings.get(sid)
            if r is not None:
                resolved = _resolve_part_refs(r, sid_to_n, segs_by_slot_n)
                if resolved is not None:
                    resolved_by_sid[sid] = resolved
                    if reader_cache is not None:
                        stored = {k: v for k, v in resolved.items() if k != "n"}
                        mode = modes.get(n)
                        pk = reader.part_key(parsed, seg, key_model, vocab_ver, mode)
                        reader_cache.put_raw(pk, stored)
                        # Also populate the mode-less key when reading matches the model's own mode.
                        if mode is None:
                            pass
                        elif reader.mode_of(resolved) == mode:
                            pk_own = reader.part_key(parsed, seg, key_model, vocab_ver, None)
                            if reader_cache.get_raw(pk_own) is None:
                                reader_cache.put_raw(pk_own, stored)
        else:
            lid = list_ids[n]
            lbl = state.list_labels.get(lid)
            if lbl and reader_cache is not None:
                pk = reader.part_key(parsed, seg, key_model, vocab_ver)
                reader_cache.put_raw(pk, lbl)

    _store_ages_in_cache(parsed, slot_ids, resolved_by_sid, state.ages_anyone, state.ages_slots,
                          state.ages_years, ages_cache)

    checked_suggest = (
        suggest_mod.check_suggestions(raw_prompt, state.raw_suggest, previous_suggest)
        if state.raw_suggest
        else {k: [] for k in suggest_mod.EMPTY}
    )
    shown_suggest = suggest_mod.shown(checked_suggest, previous_suggest)
    state.suggest_by_prompt[raw_prompt.strip()] = shown_suggest

    # Index phrase -> kind so hovering/clicking "Add Variety" on any suggested phrase costs 0 LLM calls.
    norm_prompt = re.sub(r"\s+", " ", raw_prompt.strip())
    for ph in shown_suggest.get("phrases") or []:
        text = str(ph.get("text") or "").strip().lower()
        kind = str(ph.get("kind") or "").strip()
        if text:
            state.kind_cache[(norm_prompt, text)] = kind
    # Also index every parsed slot's words -> wider_kind so FluentSlotList's per-slot
    # /suggest-kind prefetch costs 0 LLM calls instead of firing extra parent turns.
    for n, s_id in slot_ids.items():
        seg = segs_by_slot_n.get(n)
        r = state.readings.get(s_id)
        if seg is None or not isinstance(r, dict):
            continue
        words = str(seg.words or "").strip()
        if not words:
            continue
        if s_id in state.slot_wider_kinds:
            wk = state.slot_wider_kinds[s_id]
        else:
            raw_ko = str(r.get("kind_of") or "").strip()
            wk = suggest_mod._kind(raw_ko) if raw_ko else ""
            if wk.lower() in (suggest_mod.NO_KIND, words.lower()):
                wk = ""
        state.kind_cache[(norm_prompt, words.lower())] = wk
    return shown_suggest


def _canonical_masked(raw_prompt: str, profile_id: Optional[str]) -> str:
    """Derive the canonical masked template identically to ``slots._read_prompt`` (named lists expanded + exact masked)."""
    from prompt_pipeline import _profile_wildcards_and_segments
    from prompt_programs import program as prep

    try:
        wildcards, segments = _profile_wildcards_and_segments(profile_id)
        source = prep.expand_named_lists(raw_prompt, wildcards, segments).strip()
    except Exception:
        source = raw_prompt
    masked, _exact = prep.mask_exact(source)
    return masked


def _modes_satisfied(state: ParseState, clean_modes: Dict[int, str]) -> bool:
    """Return True when active readings satisfy ``clean_modes`` (including cleared overrides)."""
    from prompt_programs import reader

    for n, sid in state.slot_ids.items():
        desired = clean_modes.get(n)
        recorded = state.slot_modes.get(sid)
        r = state.readings.get(sid)
        if desired is None:
            if recorded is not None:
                return False
        else:
            if not isinstance(r, dict) or r.get("degraded"):
                return False
            if recorded != desired and reader.mode_of(r) != desired:
                return False
    for n in clean_modes:
        if n not in state.slot_ids:
            return False
    return True


# --------------------------------------------------------------------------- public entrypoints

def sync_input_image_count(
    scope_key: str,
    input_image_count: int,
    *,
    prompt: Optional[str] = None,
    profile_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> None:
    """Synchronize the session's remembered attached input-image count without starting a parse turn."""
    from prompt_programs import session as fluent_session

    cleaned = fluent_session.normalize_scope_key(scope_key)
    if not cleaned:
        return
    cnt = max(0, int(input_image_count or 0))
    pid = fluent_session._profile(profile_id)
    targets: List[ParseState] = []
    if session_id:
        if fluent_session._is_session_current_sync(pid, cleaned, session_id):
            st = fluent_session._parse_states.get((pid, cleaned, session_id))
            if st is not None:
                targets.append(st)
    else:
        for (k_pid, k_scope, k_sid), st in list(fluent_session._parse_states.items()):
            if (
                k_pid == pid
                and k_scope == cleaned
                and (not k_sid or fluent_session._is_session_current_sync(pid, cleaned, k_sid))
            ):
                targets.append(st)
    norm_prompt = prompt.strip() if isinstance(prompt, str) else None
    for st in targets:
        st.last_input_image_count = cnt
        if norm_prompt is not None:
            for pk, t in list(st.inflight.items()):
                if not t.done() and pk[0] == norm_prompt:
                    st.pending_img_count[pk] = cnt


async def ensure_parsed(
    scope_key: str,
    raw_prompt: str,
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    session_id: Optional[str] = None,
    model: Optional[str] = None,
    modes: Optional[Dict[int, str]] = None,
    elements: str = "",
    input_image_count: int = 0,
    previous_suggest: Optional[Dict[str, Any]] = None,
    force: bool = False,
    ask: Optional[Callable[..., Any]] = None,
    masked_override: Optional[str] = None,
    for_suggest: bool = False,
) -> Dict[str, Any]:
    """Ensure ``raw_prompt`` has been parsed in ONE parent turn for ``(scope_key, session_id)``.

    Coalesces concurrent ``/prepare`` and ``/suggest`` requests in EITHER order onto one
    canonical parse turn and populates ``reader_cache``, ``ages_cache``, ``input_roles``,
    and ``suggest_by_prompt`` atomically.
    """
    from prompt_programs import reader, session as fluent_session, suggest as suggest_mod
    from prompt_programs.slots import parse as parse_slots
    from prompt_programs.vocab import vocabulary

    cleaned_scope = fluent_session.normalize_scope_key(scope_key)
    if not cleaned_scope:
        return {"ok": False, "suggest": {"phrases": [], "adds": []}}

    sid = session_id or await fluent_session.live_session_id(
        cleaned_scope, profile_id=profile_id, project_id=project_id, create=True,
    )
    if not sid:
        return {"ok": False, "suggest": {"phrases": [], "adds": []}}

    state: ParseState = fluent_session.parse_state(cleaned_scope, profile_id=profile_id, session_id=sid)
    norm_raw = raw_prompt.strip()
    masked_prompt = masked_override if masked_override is not None else _canonical_masked(raw_prompt, profile_id)
    parsed = parse_slots(masked_prompt)
    vocab_ver = vocabulary().version
    key_model = model or None

    valid_slot_ns = set(range(1, len(parsed.slots()) + 1))
    if modes is not None:
        clean_modes = {int(k): str(v) for k, v in modes.items() if v in reader.MODES and int(k) in valid_slot_ns}
    elif for_suggest:
        clean_modes = _inherited_modes(state, parsed)
    else:
        clean_modes = {}

    img_count = max(0, int(input_image_count or 0))
    if for_suggest and img_count == 0 and state.last_input_image_count > 0:
        img_count = state.last_input_image_count
    elif not for_suggest:
        state.last_input_image_count = img_count

    prompt_key = (norm_raw, masked_prompt, key_model, vocab_ver)

    reader_cache = fluent_session.reader_cache(cleaned_scope, profile_id=profile_id, session_id=sid)
    ages_cache = fluent_session.ages_cache(cleaned_scope, profile_id=profile_id, session_id=sid)

    def _roles_ready(req_img_count: Optional[int] = None) -> bool:
        cnt = img_count if req_img_count is None else req_img_count
        if cnt <= 0:
            return True
        return fluent_session.get_input_roles(
            cleaned_scope, raw_prompt, cnt, profile_id=profile_id, session_id=sid,
        ) is not None

    def _active_suggest_reply() -> Dict[str, Any]:
        if previous_suggest and state.raw_suggest:
            checked = suggest_mod.check_suggestions(raw_prompt, state.raw_suggest, previous_suggest)
            return {"ok": True, "cached": True, "suggest": suggest_mod.shown(checked, previous_suggest), "session_id": sid}
        cached_suggest = state.suggest_by_prompt.get(norm_raw)
        if cached_suggest is None:
            cached_suggest = _sync_caches(
                state, parsed, raw_prompt, key_model, clean_modes,
                state.slot_ids, state.list_ids, reader_cache, ages_cache,
                previous_suggest=previous_suggest,
            )
        return {"ok": True, "cached": True, "suggest": cached_suggest, "session_id": sid}

    def _active_hit_ready(
        req_modes: Optional[Dict[int, str]] = None,
        req_img_count: Optional[int] = None,
        *,
        require_prepare: Optional[bool] = None,
    ) -> bool:
        if force or not state.has_parsed or state.active_prompt_key != prompt_key:
            return False
        need_prep = (not for_suggest) if require_prepare is None else require_prepare
        if not need_prep:
            return True
        if any((state.readings.get(s_id) or {}).get("degraded") for s_id in state.slot_ids.values()):
            return False
        eff_modes = clean_modes if req_modes is None else req_modes
        return _modes_satisfied(state, eff_modes) and _roles_ready(req_img_count)

    if _active_hit_ready():
        if not for_suggest and clean_modes != state.active_modes:
            _sync_caches(
                state, parsed, raw_prompt, key_model, clean_modes,
                state.slot_ids, state.list_ids, reader_cache, ages_cache,
                previous_suggest=previous_suggest,
            )
            state.active_modes = dict(clean_modes)
        return _active_suggest_reply()

    async def _await_inflight(inflight_task: asyncio.Task) -> Dict[str, Any]:
        try:
            return await asyncio.shield(inflight_task)
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            if inflight_task.cancelled() and (cur is None or cur.cancelling() == 0):
                raise fluent_session.StaleSessionError("Fluent parse task was canceled") from None
            raise

    # Canonical single-flight coalescing across /prepare and /suggest in EITHER order.
    existing_task = state.inflight.get(prompt_key)
    if existing_task is not None and not existing_task.done():
        my_pending_modes: Optional[Dict[int, str]] = None
        if not for_suggest:
            my_pending_modes = dict(clean_modes)
            state.pending_modes[prompt_key] = my_pending_modes
            state.pending_img_count[prompt_key] = img_count
        try:
            res = await _await_inflight(existing_task)
        finally:
            if my_pending_modes is not None and state.pending_modes.get(prompt_key) is my_pending_modes:
                state.pending_modes.pop(prompt_key, None)
                state.pending_img_count.pop(prompt_key, None)
        if for_suggest:
            res_sid = res.get("session_id") if isinstance(res, dict) else None
            res_state = (
                fluent_session.parse_state(cleaned_scope, profile_id=profile_id, session_id=res_sid)
                if res_sid and res_sid != sid
                else state
            )
            if previous_suggest and res_state.raw_suggest:
                checked = suggest_mod.check_suggestions(raw_prompt, res_state.raw_suggest, previous_suggest)
                return {
                    "ok": True,
                    "cached": True,
                    "suggest": suggest_mod.shown(checked, previous_suggest),
                    "session_id": res_sid or sid,
                }
            return res
        res_sid = res.get("session_id") if isinstance(res, dict) else None
        if res_sid and res_sid != sid:
            sid = res_sid
            state = fluent_session.parse_state(cleaned_scope, profile_id=profile_id, session_id=sid)
            reader_cache = fluent_session.reader_cache(cleaned_scope, profile_id=profile_id, session_id=sid)
            ages_cache = fluent_session.ages_cache(cleaned_scope, profile_id=profile_id, session_id=sid)
        if _active_hit_ready():
            if clean_modes != state.active_modes:
                _sync_caches(
                    state, parsed, raw_prompt, key_model, clean_modes,
                    state.slot_ids, state.list_ids, reader_cache, ages_cache,
                    previous_suggest=previous_suggest,
                )
                state.active_modes = dict(clean_modes)
            return _active_suggest_reply()

    async def _run() -> Dict[str, Any]:
        # If a /prepare arrived while this queued /suggest waited on parse_lock, its explicit
        # modes (including cleared {}) and image count (including 0 or decreased) are authoritative.
        eff_modes = dict(clean_modes)
        eff_img_count = img_count
        has_pending_prepare = False
        if for_suggest:
            if prompt_key in state.pending_modes:
                eff_modes = dict(state.pending_modes[prompt_key])
                has_pending_prepare = True
            if prompt_key in state.pending_img_count:
                eff_img_count = state.pending_img_count[prompt_key]
                has_pending_prepare = True

        # Re-check after waiting on parse_lock / sibling edits.
        if _active_hit_ready(eff_modes, eff_img_count, require_prepare=(not for_suggest or has_pending_prepare)):
            if (not for_suggest or has_pending_prepare) and eff_modes != state.active_modes:
                _sync_caches(
                    state, parsed, raw_prompt, key_model, eff_modes,
                    state.slot_ids, state.list_ids, reader_cache, ages_cache,
                    previous_suggest=previous_suggest,
                )
                state.active_modes = dict(eff_modes)
            state.pending_modes.pop(prompt_key, None)
            state.pending_img_count.pop(prompt_key, None)
            return _active_suggest_reply()

        cur_sid = sid
        cur_state = state
        cur_reader_cache = reader_cache
        cur_ages_cache = ages_cache

        slot_ids, list_ids, new_ids, edited_ids, mode_changed_ids = _assign_stable_ids(cur_state, parsed, eff_modes)
        tagged = render_tagged(parsed, slot_ids, list_ids)
        is_initial = (not cur_state.has_parsed) or force
        active_sids = set(slot_ids.values())
        active_lids = set(list_ids.values())
        broken_link_ids = [] if is_initial else _broken_link_sids(
            cur_state, active_sids, edited_ids, current_prompt=masked_prompt,
        )

        required_slots = set(slot_ids.values()) if is_initial else (
            (set(new_ids) | set(edited_ids) | set(mode_changed_ids) | set(broken_link_ids)) & active_sids
        )
        # Also require any slot whose prior reading is missing/degraded.
        for s_id in slot_ids.values():
            prev_r = cur_state.readings.get(s_id)
            if prev_r is None or prev_r.get("degraded"):
                required_slots.add(s_id)
        required_lists = set(list_ids.values()) if is_initial else (
            (set(new_ids) | set(edited_ids)) & active_lids
        )
        for l_id in list_ids.values():
            if l_id not in cur_state.list_labels:
                required_lists.add(l_id)

        need_input_roles = bool(eff_img_count > 0 and (is_initial or not _roles_ready(eff_img_count)))

        if is_initial:
            user_text = build_initial_parse_prompt(
                masked_prompt, tagged, slot_ids, list_ids, eff_modes, parsed,
                elements="", input_image_count=eff_img_count,
            )
            op = "parse_prompt"
            n_slots = len(slot_ids)
            label = f"Parse prompt ({n_slots} slot{'s' if n_slots != 1 else ''})"
        else:
            retry_sids = [
                s_id for s_id in sorted(required_slots)
                if s_id not in new_ids and s_id not in edited_ids
                and s_id not in mode_changed_ids and s_id not in broken_link_ids
            ]
            user_text = build_delta_parse_prompt(
                cur_state.last_tagged, tagged, new_ids, [*edited_ids, *retry_sids], mode_changed_ids,
                slot_ids, eff_modes, parsed, elements="",
                broken_link_ids=broken_link_ids,
                input_image_count=eff_img_count,
                need_input_roles=need_input_roles,
                years_due=[s_id for s_id in _years_due(cur_state) if s_id in active_sids],
            )
            op = "parse_prompt_delta"
            label = "Update parsed prompt (delta)"

        # Instantaneous zero-LLM context rollover before sending a turn that would cross budget.
        rolled_over = False
        prior_readings_exact: Dict[Tuple[int, str, Optional[str]], Dict[str, Any]] = {}
        prior_readings_by_slot: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = {}

        def _apply_rollover(new_sid: str) -> None:
            nonlocal cur_sid, cur_state, cur_reader_cache, cur_ages_cache
            nonlocal slot_ids, list_ids, new_ids, edited_ids, mode_changed_ids
            nonlocal tagged, is_initial, active_sids, active_lids, broken_link_ids
            nonlocal required_slots, required_lists, need_input_roles
            nonlocal user_text, op, label, rolled_over
            for old_n, old_s_id in cur_state.slot_ids.items():
                old_r = cur_state.readings.get(old_s_id)
                if isinstance(old_r, dict) and not old_r.get("degraded"):
                    old_w = cur_state.slot_words.get(old_s_id, "")
                    old_m = cur_state.slot_modes.get(old_s_id)
                    prior_readings_exact[(old_n, old_w, old_m)] = old_r
                    prior_readings_by_slot.setdefault((old_w, old_m), old_r)
            cur_sid = new_sid
            cur_state = fluent_session.parse_state(cleaned_scope, profile_id=profile_id, session_id=cur_sid)
            cur_reader_cache = fluent_session.reader_cache(
                cleaned_scope, profile_id=profile_id, session_id=cur_sid,
            )
            cur_ages_cache = fluent_session.ages_cache(
                cleaned_scope, profile_id=profile_id, session_id=cur_sid,
            )
            slot_ids, list_ids, new_ids, edited_ids, mode_changed_ids = _assign_stable_ids(
                cur_state, parsed, eff_modes,
            )
            tagged = render_tagged(parsed, slot_ids, list_ids)
            is_initial = True
            active_sids = set(slot_ids.values())
            active_lids = set(list_ids.values())
            broken_link_ids = []
            required_slots = set(active_sids)
            required_lists = set(active_lids)
            need_input_roles = bool(eff_img_count > 0)
            user_text = build_initial_parse_prompt(
                masked_prompt, tagged, slot_ids, list_ids, eff_modes, parsed,
                elements="", input_image_count=eff_img_count,
            )
            op = "parse_prompt"
            n_slots = len(slot_ids)
            label = f"Parse prompt ({n_slots} slot{'s' if n_slots != 1 else ''})"
            rolled_over = True

        if ask is None:
            new_sid, did_roll = await fluent_session.rollover_parent_if_needed(
                cleaned_scope,
                user_text,
                profile_id=profile_id,
                project_id=project_id,
                session_id=cur_sid,
                image_count=eff_img_count,
            )
            if did_roll and new_sid and new_sid != cur_sid:
                _apply_rollover(new_sid)

        def _make_parent_ask() -> Callable[..., Any]:
            if ask is not None:
                return ask
            # ensure_parsed owns context rollover explicitly before each attempt so
            # ask_parent never silently swaps sessions behind cur_sid on a retry.
            return fluent_session.parent_ask(
                cleaned_scope,
                profile_id=profile_id,
                session_id=cur_sid,
                op=op,
                label=label,
                allow_rollover=False,
            )

        parent_ask = _make_parent_ask()

        # Call parent with one conversational retry on malformed JSON or validation errors,
        # validating each reply first and merging valid Attempt 1 updates by stable ID so invalid
        # retry values never erase valid Attempt 0 readings.
        val_slots: Dict[str, Dict[str, Any]] = {}
        val_lists: Dict[str, str] = {}
        parsed_ages: Optional[Dict[str, Any]] = None
        raw_suggest: Optional[Dict[str, Any]] = None
        parsed_roles: Optional[List[Any]] = None
        last_errors: List[str] = []

        acc_val_slots: Dict[str, Dict[str, Any]] = {}
        acc_val_lists: Dict[str, str] = {}
        acc_val_ages: Optional[Dict[str, Any]] = None
        acc_val_suggest: Optional[Dict[str, Any]] = None
        acc_val_roles: Optional[List[Any]] = None

        for attempt in range(2):
            turn_prompt = user_text
            if attempt > 0:
                issue_list = "\n".join(f"- {e}" for e in last_errors) if last_errors else "- Reply was not a valid JSON object."
                turn_prompt = (
                    "I couldn't apply your last JSON reply because of these issues:\n"
                    f"{issue_list}\n\n"
                    'Reminder: each slot under `"slots"` MUST keep `"kind"`, `"label"`, `"names"` (`"kind"` or `"one"`), '
                    '`"category"`, `"lead"`, `"brief"`, `"kind_of"`, `"wider_kind"` at the top level of the slot object, '
                    'with its kind-specific fields in a sibling nested object named after `"kind"` (do NOT put `"kind"`/`"label"`/`"names"` inside the nested object):\n'
                    "```json\n"
                    '{"slots": {"s1": {"kind": "animal", "label": "cat", "names": "kind", "category": "", "lead": "", '
                    '"brief": false, "kind_of": "", "wider_kind": "animal", '
                    '"animal": {"noun": "cat", "vary": ["life_stage"], "type": "", "breed": "", "stated": {}}}, '
                    '"s2": {"kind": "free", "label": "setting", "names": "kind", "category": "setting", "lead": "", '
                    '"brief": false, "kind_of": "", "wider_kind": "", '
                    '"free": {"about": "the setting", "lists": []}}}}\n'
                    "```\n"
                    "Please return a corrected fenced `json` block fixing those fields."
                )
                if ask is None:
                    retry_sid, retry_rolled = await fluent_session.rollover_parent_if_needed(
                        cleaned_scope,
                        turn_prompt,
                        profile_id=profile_id,
                        project_id=project_id,
                        session_id=cur_sid,
                        image_count=eff_img_count,
                    )
                    if retry_rolled and retry_sid and retry_sid != cur_sid:
                        _apply_rollover(retry_sid)
                        parent_ask = _make_parent_ask()
                        acc_val_slots = {}
                        acc_val_lists = {}
                        acc_val_ages = None
                        acc_val_suggest = None
                        acc_val_roles = None
                        turn_prompt = user_text
            reply = await parent_ask(
                [{"role": "user", "content": turn_prompt}],
                project_id,
                UNIFIED_PARSE_TOKENS,
            )
            got = extract_json_object(reply)
            if got is None:
                last_errors = ["No JSON object found in your reply."]
                if attempt > 0:
                    val_slots, val_lists, parsed_ages, raw_suggest, parsed_roles = (
                        acc_val_slots, acc_val_lists, acc_val_ages, acc_val_suggest, acc_val_roles,
                    )
                continue

            strict = attempt == 0
            rem_slots = required_slots if attempt == 0 else (required_slots - set(acc_val_slots.keys()))
            rem_lists = required_lists if attempt == 0 else (required_lists - set(acc_val_lists.keys()))
            cur_slots, cur_lists, cur_ages, cur_suggest, cur_roles, errs = _validate_delta_response(
                got, parsed, slot_ids, list_ids, eff_modes,
                rem_slots, rem_lists, is_initial=is_initial, strict=strict,
                input_image_count=eff_img_count,
                require_input_roles=(need_input_roles and acc_val_roles is None),
                strict_slot_ids=(set(acc_val_slots.keys()) if attempt > 0 else None),
                years_due=_years_due(cur_state) if not is_initial else (),
                before=cur_state.readings if not is_initial else None,
            )
            raw_slots_for_wk, _ = _extract_raw_maps(got, slot_ids, list_ids)
            from prompt_programs import suggest as _suggest_mod
            sid_to_n_wk = {s_id: n for n, s_id in slot_ids.items()}
            segs_wk = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "slot"}
            for wk_sid, wk_raw in raw_slots_for_wk.items():
                if isinstance(wk_raw, dict) and "wider_kind" in wk_raw:
                    raw_wk = str(wk_raw.get("wider_kind") or "").strip()
                    norm_wk = _suggest_mod._kind(raw_wk) if raw_wk else ""
                    sw = str(segs_wk[sid_to_n_wk[wk_sid]].words or "").strip()
                    if norm_wk.lower() in (_suggest_mod.NO_KIND, sw.lower()):
                        norm_wk = ""
                    cur_state.slot_wider_kinds[wk_sid] = norm_wk
            if attempt == 0:
                val_slots, val_lists, parsed_ages, raw_suggest, parsed_roles = (
                    cur_slots, cur_lists, cur_ages, cur_suggest, cur_roles,
                )
                acc_val_slots = dict(cur_slots)
                acc_val_lists = dict(cur_lists)
                acc_val_ages = cur_ages
                acc_val_suggest = cur_suggest
                acc_val_roles = cur_roles
            else:
                val_slots = {**acc_val_slots, **cur_slots}
                val_lists = {**acc_val_lists, **cur_lists}
                if acc_val_ages is not None and cur_ages is not None:
                    merged_anyone = (
                        cur_ages["anyone"] if cur_ages.get("anyone") is not None else acc_val_ages.get("anyone")
                    )
                    merged_age_slots = {
                        **(acc_val_ages.get("slots") or {}),
                        **(cur_ages.get("slots") or {}),
                    }
                    merged_years = dict(acc_val_ages.get("years") or {})
                    merged_years.update({k: v for k, v in (cur_ages.get("years") or {}).items() if v or not merged_years.get(k)})
                    parsed_ages = {"anyone": merged_anyone, "slots": merged_age_slots, "years": merged_years}
                else:
                    parsed_ages = cur_ages if cur_ages is not None else acc_val_ages
                raw_suggest = cur_suggest if cur_suggest is not None else acc_val_suggest
                parsed_roles = cur_roles if cur_roles is not None else acc_val_roles
            if not errs:
                last_errors = []
                break
            last_errors = errs
            log.info(f"[unified_parse] attempt {attempt + 1} validation issues: {errs}")

        # Merge validated results into ParseState with semantic stability preservation.
        segs_by_slot_n = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "slot"}
        segs_by_list_n = {n: seg for kind, n, seg in _marked_parts(parsed) if kind == "list"}
        broken_set = set(broken_link_ids)
        for s_id in _years_due(cur_state):
            cur_state.ages_years[s_id] = []   # until this turn's own, below: never what the prompt said before

        for n, s_id in slot_ids.items():
            seg = segs_by_slot_n[n]
            now_seen = reader.seen_in(parsed, seg)
            prev_r = cur_state.readings.get(s_id)
            if s_id in val_slots:
                new_r = val_slots[s_id]
                carry_r = (
                    prior_readings_exact.get((n, seg.words, eff_modes.get(n)))
                    or prior_readings_by_slot.get((seg.words, eff_modes.get(n)))
                ) if rolled_over else None
                if (
                    rolled_over
                    and carry_r is not None
                    and _semantic_reading(carry_r) == _semantic_reading(new_r)
                ):
                    # Parent rolled over due to context budget, and the fresh parent produced the
                    # exact same semantic reading: keep seen/scene intact so existing slot pools stay put!
                    prev_seen = carry_r.get("seen") if isinstance(carry_r.get("seen"), dict) else now_seen
                    kept_seen = {
                        **prev_seen,
                        "rest": now_seen["rest"],
                        "read_rest": prev_seen.get("read_rest", prev_seen.get("rest", now_seen["rest"])),
                    }
                    cur_state.readings[s_id] = {**new_r, "n": n, "seen": kept_seen}
                elif (
                    not is_initial
                    and prev_r is not None
                    and not prev_r.get("degraded")
                    and s_id not in new_ids
                    and s_id not in edited_ids
                    and s_id not in mode_changed_ids
                    and s_id not in broken_set
                    and _semantic_reading(prev_r) == _semantic_reading(new_r)
                ):
                    # Model echoed an unchanged slot identically: keep its exact seen/scene so its pool stays put!
                    prev_seen = prev_r.get("seen") if isinstance(prev_r.get("seen"), dict) else now_seen
                    kept_seen = {
                        **prev_seen,
                        "rest": now_seen["rest"],
                        "read_rest": prev_seen.get("read_rest", prev_seen.get("rest", now_seen["rest"])),
                    }
                    cur_state.readings[s_id] = {**prev_r, "n": n, "seen": kept_seen}
                else:
                    # Genuine new, edited, broken-link, or scene-affected reading.
                    seen_meta = dict(now_seen)
                    if (
                        not is_initial
                        and prev_r is not None
                        and s_id not in new_ids
                        and s_id not in edited_ids
                        and s_id not in mode_changed_ids
                    ):
                        # Scene edit elsewhere changed this slot's meaning -> distinct pool key.
                        seen_meta["scene"] = reader.scene_mark(now_seen["rest"])
                    cur_state.readings[s_id] = {**new_r, "seen": seen_meta}
            elif prev_r is not None and not prev_r.get("degraded") and s_id not in required_slots:
                # Omitted in delta -> locked in! Update lead/rest cleanly while preserving pool key.
                before_map = reader.leads(parsed)
                fit = reader.fit_lead(str(prev_r.get("lead") or ""), before_map.get(n, ""))
                prev_seen = prev_r.get("seen") if isinstance(prev_r.get("seen"), dict) else now_seen
                kept_seen = {
                    **prev_seen,
                    "rest": now_seen["rest"],
                    "read_rest": prev_seen.get("read_rest", prev_seen.get("rest", now_seen["rest"])),
                }
                cur_state.readings[s_id] = {
                    **prev_r,
                    "n": n,
                    "lead": fit if fit is not None else str(prev_r.get("lead") or ""),
                    "seen": kept_seen,
                }
            else:
                # Degraded fallback if model failed twice or omitted a required slot.
                cur_state.readings[s_id] = {
                    "n": n,
                    "kind": "free",
                    "label": seg.words,
                    "lead": "",
                    "category": "",
                    "free": {"about": seg.words, "lists": []},
                    "degraded": True,
                    "reason": "; ".join(last_errors)[:200] or "parse failed",
                    "seen": now_seen,
                }
            cur_state.slot_words[s_id] = seg.words
            cur_state.slot_modes[s_id] = eff_modes.get(n)

        for n, l_id in list_ids.items():
            seg = segs_by_list_n[n]
            if l_id in val_lists:
                cur_state.list_labels[l_id] = val_lists[l_id]
            elif l_id not in cur_state.list_labels:
                cur_state.list_labels[l_id] = (seg.options[0] if getattr(seg, "options", None) else "choice")[:30]
            cur_state.list_texts[l_id] = seg.text

        # Prune deleted slots/lists from state.
        for dead in list(cur_state.readings.keys()):
            if dead not in active_sids:
                cur_state.readings.pop(dead, None)
                cur_state.slot_words.pop(dead, None)
                cur_state.slot_modes.pop(dead, None)
                cur_state.slot_wider_kinds.pop(dead, None)
                cur_state.ages_slots.pop(dead, None)
                cur_state.ages_years.pop(dead, None)
        for dead in list(cur_state.list_labels.keys()):
            if dead not in active_lids:
                cur_state.list_labels.pop(dead, None)
                cur_state.list_texts.pop(dead, None)

        if parsed_ages is not None:
            if parsed_ages.get("anyone"):
                cur_state.ages_anyone = str(parsed_ages["anyone"])
            for s_id, stage in (parsed_ages.get("slots") or {}).items():
                if s_id in active_sids:
                    cur_state.ages_slots[s_id] = stage
            for s_id, span in (parsed_ages.get("years") or {}).items():
                if s_id in active_sids:
                    cur_state.ages_years[s_id] = span

        if raw_suggest is not None:
            cur_state.raw_suggest = raw_suggest

        if parsed_roles is not None and eff_img_count > 0:
            fluent_session.record_input_roles(
                cleaned_scope, raw_prompt, eff_img_count, parsed_roles,
                profile_id=profile_id, session_id=cur_sid,
            )

        cur_state.has_parsed = True
        cur_state.last_raw_prompt = raw_prompt
        cur_state.last_masked_prompt = masked_prompt
        cur_state.last_parsed = parsed
        cur_state.last_tagged = tagged
        cur_state.last_modes = dict(eff_modes)
        cur_state.slot_ids = dict(slot_ids)
        cur_state.list_ids = dict(list_ids)

        shown_suggest = _sync_caches(
            cur_state, parsed, raw_prompt, model, eff_modes,
            slot_ids, list_ids, cur_reader_cache, cur_ages_cache,
            previous_suggest=previous_suggest,
        )
        cur_state.active_prompt_key = prompt_key
        cur_state.active_modes = dict(eff_modes)
        cur_state.pending_modes.pop(prompt_key, None)
        cur_state.pending_img_count.pop(prompt_key, None)
        if cur_state is not state:
            state.pending_modes.pop(prompt_key, None)
            state.pending_img_count.pop(prompt_key, None)
        return {"ok": True, "cached": False, "suggest": shown_suggest, "session_id": cur_sid}

    async def _run_locked() -> Dict[str, Any]:
        async with state.parse_lock:
            return await _run()

    def _cleanup_task(done_task: asyncio.Task) -> None:
        if state.inflight.get(prompt_key) is done_task:
            state.inflight.pop(prompt_key, None)
            state.pending_modes.pop(prompt_key, None)
            state.pending_img_count.pop(prompt_key, None)

    task = asyncio.ensure_future(_run_locked())
    state.inflight[prompt_key] = task
    task.add_done_callback(_cleanup_task)
    return await _await_inflight(task)


async def lookup_kind(
    scope_key: str,
    raw_prompt: str,
    start: int,
    end: int,
    *,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    session_id: Optional[str] = None,
    ask: Optional[Callable[..., Any]] = None,
) -> str:
    """Resolve the wider kind of ``raw_prompt[start:end]`` for 'Add Variety'.

    1. Checks the session's already-parsed ``suggest.phrases`` / ``kind_cache`` (0 LLM calls).
    2. For arbitrary custom highlights not already parsed, runs ONE quick follow-up turn
       on the Fluent parent session (Draft D) and caches the result.
    """
    from prompt_programs import session as fluent_session
    from prompt_programs.suggest import _MARKS, NO_KIND, _kind, hidden

    words = raw_prompt[start:end].strip() if 0 <= start < end <= len(raw_prompt) else ""
    if not words or _MARKS.search(words):
        return ""
    cleaned_scope = fluent_session.normalize_scope_key(scope_key)
    if not cleaned_scope:
        return ""
    sid = session_id or await fluent_session.live_session_id(
        cleaned_scope, profile_id=profile_id, project_id=project_id, create=True,
    )
    if not sid:
        return ""

    state: ParseState = fluent_session.parse_state(cleaned_scope, profile_id=profile_id, session_id=sid)
    norm_prompt = re.sub(r"\s+", " ", raw_prompt.strip())
    cache_key = (norm_prompt, words.lower())
    if cache_key in state.kind_cache:
        return state.kind_cache[cache_key]

    # Wait for any in-flight parse_prompt (including retries) before hitting the parent session,
    # then re-check kind_cache (parsed slots and suggested phrases hit with 0 LLM calls).
    async with state.parse_lock:
        if cache_key in state.kind_cache:
            return state.kind_cache[cache_key]

        words_preview = (words[:32] + "…") if len(words) > 32 else words
        parent_ask = ask or fluent_session.parent_ask(
            cleaned_scope,
            profile_id=profile_id,
            session_id=sid,
            op="suggest_kind",
            label=f"Suggest kind: {words_preview}",
        )
        turn = build_custom_kind_prompt(hidden(raw_prompt), words)
        try:
            reply = await parent_ask([{"role": "user", "content": turn}], project_id, CUSTOM_KIND_TOKENS)
        except fluent_session.StaleSessionError:
            return ""

        kind = ""
        got = extract_json_object(reply)
        if isinstance(got, dict) and isinstance(got.get("kind"), str):
            kind = _kind(got["kind"])
        if not kind:
            lines = [ln.strip() for ln in str(reply or "").strip().splitlines() if ln.strip() and not ln.strip().startswith("```")]
            if lines:
                kind = _kind(lines[0].strip().strip('"\'').strip(".").strip('"\''))
        if kind.lower() in (NO_KIND, words.lower()):
            kind = ""
        state.kind_cache[cache_key] = kind
        return kind


__all__ = [
    "ParseState",
    "build_custom_kind_prompt",
    "build_delta_parse_prompt",
    "build_initial_parse_prompt",
    "ensure_parsed",
    "extract_json_object",
    "lookup_kind",
    "render_tagged",
    "unified_system_prompt",
]
