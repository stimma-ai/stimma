"""Server-side generate-time prompt pipeline.

The exact counterpart of the frontend's interactive pipeline
(frontend/src/utils/promptProcessor.ts + useSubmissionQueue.ts), for
generations that run with no client attached (post-processing chain steps).
The behavior must stay in lockstep with the client implementation — users
expect a chain-step prompt to be treated identically to one submitted from
the editor:

  1. Resolve wildcards — expand {{name}} (segments first, then wildcards)
     and inline {a|b|c}, preserving # comments and [verbatim] markers for
     the LLM steps.
  2. Enhance (autoImprove) — family-aware LLM rewrite with [verbatim]
     protection and a 3-attempt retry when placeholders get dropped
     (fails generation if no attempt passes validation; the per-image
     improver of Fluent and Direct sends the prompt as filled instead).
     Skipped in Ideogram JSON mode — that runs post-resolve (step 5).
  3. Translate — same verbatim protection; unknown language codes are a
     no-op (mirrors translateViaApi).
  4. Final cleanup — strip # comments, unwrap <slots> (their words as
     written; only Fluent varies them) and [verbatim], and resolve any
     wildcard syntax the LLM may have introduced.
  5. Ideogram JSON — when Enhance is on and the tool is Ideogram 4,
     convert the fully-resolved prompt to structured JSON (final step):
     a caption of the whole image, or for an edit (input images, Ideogram
     4.6) an instruction caption.

All steps are non-destructive: the stored step prompt is untouched; only
the prompt actually sent to the tool is transformed.
"""

from __future__ import annotations

import random
import json
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.logging import get_logger
from lora_notes import lora_context_signature, prepend_missing_triggers
from prompt_programs.slots import unwrap_slots

log = get_logger(__name__)

# Matches improveViaApi/translateViaApi in useSubmissionQueue.ts.
_MAX_LLM_RETRIES = 3


# --- promptProcessor.ts ports -------------------------------------------------

def extract_verbatim(
    prompt: str, *, preserve_h3_structure: bool = False
) -> Tuple[str, List[Dict[str, str]]]:
    """Extract [verbatim] segments and replace with placeholders (before LLM)."""
    segments: List[Dict[str, str]] = []

    def _repl(match: re.Match) -> str:
        if preserve_h3_structure and (
            re.fullmatch(r"Shot\s+\d+", match.group(1), re.IGNORECASE)
            or prompt[max(0, match.start() - 3):match.start()] == "<d>"
        ):
            return match.group(0)
        placeholder = f"__VERBATIM_{chr(65 + len(segments))}__"  # A, B, C, ...
        segments.append({"placeholder": placeholder, "original": match.group(1)})
        return placeholder

    processed = re.sub(r"\[([^\[\]]+)\]", _repl, prompt)
    return processed, segments


def restore_verbatim(
    prompt: str, segments: List[Dict[str, str]], *, include_brackets: bool = True
) -> str:
    """Restore [verbatim] segments from placeholders (after LLM)."""
    result = prompt
    for segment in segments:
        restored = f"[{segment['original']}]" if include_brackets else segment["original"]
        result = result.replace(segment["placeholder"], restored, 1)
    return result


def verify_verbatim_preserved(output: str, segments: List[Dict[str, str]]) -> bool:
    """True when every placeholder survived the LLM rewrite."""
    return all(segment["placeholder"] in output for segment in segments)


# Fixed values (a slot's drawn value) stay visible to the improver, wrapped in
# marks it must copy exactly; unlike [verbatim] placeholders it can still see
# who the person is and write around them.
_MARK_OPEN, _MARK_CLOSE = "⟦", "⟧"
_MARKED_RE = re.compile(r"⟦([^⟦⟧]*)⟧")


def mark_values(prompt: str, spans: Sequence[Sequence[Any]]) -> str:
    """Wrap each (start, end, ...) span of the prompt in ⟦ ⟧. A span that is empty,
    out of range or overlaps an earlier one is left unmarked."""
    out: List[str] = []
    pos = 0
    for span in sorted(spans or [], key=lambda s: (int(s[0]), int(s[1]))):
        start, end = int(span[0]), int(span[1])
        if start < pos or end <= start or end > len(prompt) or not prompt[start:end].strip():
            log.warning(f"[prompt-pipeline] Skipped a fixed span that does not fit the prompt ({start}, {end})")
            continue
        out += [prompt[pos:start], _MARK_OPEN, prompt[start:end], _MARK_CLOSE]
        pos = end
    out.append(prompt[pos:])
    return "".join(out)


def _reference_spans(prompt: str, taken: Optional[Sequence[Sequence[Any]]]) -> List[Tuple[int, int]]:
    """Where the prompt's input references sit, leaving those inside a span already taken,
    a [verbatim] (kept already) or a # comment line."""
    from prompt_programs.slots import REFERENCE_RE
    taken = [(int(s[0]), int(s[1])) for s in taken or []]
    taken += [m.span() for m in re.finditer(r"\[[^\[\]]+\]|^[ \t]*#.*$", prompt, re.MULTILINE)]
    return [m.span() for m in REFERENCE_RE.finditer(prompt)
            if not any(a < m.end() and m.start() < b for a, b in taken)]


def marked_values(text: str) -> List[str]:
    """The values inside ⟦ ⟧ marks, in order."""
    return _MARKED_RE.findall(text)


def spans_of_marks(text: str) -> Tuple[str, List[Tuple[int, int]]]:
    """The text with its marks removed, and where each marked value now sits."""
    out: List[str] = []
    spans: List[Tuple[int, int]] = []
    length = pos = 0
    for match in _MARKED_RE.finditer(text):
        before = text[pos:match.start()]
        out += [before, match.group(1)]
        length += len(before)
        spans.append((length, length + len(match.group(1))))
        length += len(match.group(1))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out), spans


def verify_and_unmark(output: str, values: Sequence[str]) -> Optional[str]:
    """The output without its marks when every value came back exactly; None otherwise.
    The marks are how the model is told what to copy: a value copied exactly with its
    marks dropped is still a good answer."""
    plain = output.replace(_MARK_OPEN, "").replace(_MARK_CLOSE, "")
    # A value counts where it stands whole: "short" inside "shorts" is not the value.
    # One that opens a sentence may come back with a capital ("⟦The pale light ...⟧", or
    # "The ⟦pale light ...⟧" with its article outside the marks): the same words. Elsewhere a
    # capital is a change ("a ⟦Young woman⟧").
    def whole(v: str) -> int:
        n = len(re.findall(rf"(?<!\w){re.escape(v)}(?!\w)", plain))
        if v[:1].isalpha() and v[:1].islower():
            n += len(re.findall(rf"(?:^|(?<=[.!?])\s+|(?<=\n))\s*{re.escape(v[0].upper() + v[1:])}(?!\w)", plain))
        return n
    if any(whole(v) < n for v, n in Counter(values).items()):
        return None
    # A value that opens with its own article sometimes gets a second one written
    # before its mark ("A ⟦a 31-year-old⟧ man"): keep one, with the outer one's capital.
    def one_article(m: re.Match) -> str:
        inner = m.group(2)
        return (inner.capitalize() if m.group(1)[0].isupper() else inner) + m.group(3)
    return re.sub(
        rf"(?<!\w)(an?|the)\s+{re.escape(_MARK_OPEN)}(an?|the)(\s)", one_article, output, flags=re.IGNORECASE,
    ).replace(_MARK_OPEN, "").replace(_MARK_CLOSE, "")


def strip_comments(prompt: str) -> str:
    """Drop # comment lines (they guide Enhance but never reach the tool)."""
    kept = [line for line in prompt.split("\n") if not line.lstrip().startswith("#")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def unwrap_verbatim(prompt: str) -> str:
    """Drop the [ ] markers — the final prompt uses the text directly."""
    return re.sub(r"\[([^\[\]]+)\]", r"\1", prompt)


def expand_named_wildcards(
    prompt: str,
    wildcards: List[Dict[str, Any]],
    segments: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Replace each {{name}} with a segment's fixed content (checked first) or
    a random value from the matching wildcard list. Unknown names stay as-is."""
    if not wildcards and not segments:
        return prompt

    wildcard_lookup = {str(w["name"]).lower(): w.get("values") or [] for w in wildcards}
    segment_lookup = {str(s["name"]).lower(): s.get("content", "") for s in (segments or [])}

    def _repl(match: re.Match) -> str:
        key = match.group(1).strip().lower()
        if key in segment_lookup:
            return segment_lookup[key]
        values = wildcard_lookup.get(key)
        if not values:
            return match.group(0)
        return random.choice(values)

    return re.sub(r"\{\{([^{}]+)\}\}", _repl, prompt)


def expand_wildcards(prompt: str) -> str:
    """Replace each inline {a|b|c} with a random option ({foo} → "foo").
    Unresolved {{name}} tokens are protected so this pass can't eat their
    inner braces."""
    protected: List[str] = []

    def _protect(match: re.Match) -> str:
        protected.append(match.group(0))
        return f"\x00{len(protected) - 1}\x00"

    result = re.sub(r"\{\{[^{}]+\}\}", _protect, prompt)

    def _pick(match: re.Match) -> str:
        choices = [s.strip() for s in match.group(1).split("|")]
        return random.choice(choices)

    result = re.sub(r"\{([^{}]+)\}", _pick, result)
    return re.sub("\x00(\\d+)\x00", lambda m: protected[int(m.group(1))], result)


def process_final_prompt(
    prompt: str,
    wildcards: Optional[List[Dict[str, Any]]] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
    preserve_brackets: bool = False,
) -> str:
    """Final resolve: {{name}} first (segment content gets further processing),
    then strip comments, unwrap <slots> and verbatim, expand inline wildcards."""
    result = prompt
    if wildcards or segments:
        result = expand_named_wildcards(result, wildcards or [], segments)
    result = strip_comments(result)
    result = unwrap_slots(result)
    if not preserve_brackets:
        result = unwrap_verbatim(result)
    result = expand_wildcards(result)
    return result


def resolve_wildcards_for_llm(
    prompt: str,
    wildcards: Optional[List[Dict[str, Any]]] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Resolve random prompt syntax before any LLM step, while preserving
    comments and [verbatim] markers."""
    result = prompt
    if wildcards or segments:
        result = expand_named_wildcards(result, wildcards or [], segments)
    return expand_wildcards(result)


def draw_marked(
    prompt: str,
    wildcards: Optional[List[Dict[str, Any]]] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, List[Tuple[int, int]]]:
    """Direct's fill for the per-image improver: the prompt with its lists and saved
    wildcards drawn and its <slots> as their words, comment lines and [exact text] still
    in place; and where each drawn value stands in it, for the improver to keep exactly.

    It draws exactly as Direct does without the improver (resolve_wildcards_for_llm,
    then process_final_prompt's second pass), in the same order, so the same seed draws
    the same text. Each saved value and each list option is one value, marked whole
    with whatever it drew inside it; a segment's own words are not a draw. A value drawn
    inside a comment line or [exact text] is not one of them: the first is never
    repeated and the second is already kept."""
    has_sources = bool(wildcards or segments)
    wildcard_lookup = {str(w["name"]).lower(): w.get("values") or [] for w in (wildcards or [])}
    segment_lookup = {str(sg["name"]).lower(): sg.get("content", "") for sg in (segments or [])}

    def named(text: str) -> str:  # expand_named_wildcards, marking each drawn value
        if not has_sources:
            return text

        def repl(match: re.Match) -> str:
            key = match.group(1).strip().lower()
            if key in segment_lookup:
                return segment_lookup[key]
            values = wildcard_lookup.get(key)
            if not values:
                return match.group(0)
            return _marked(random.choice(values))
        return _NAMED_RE.sub(repl, text)

    def lists(text: str, *, skip_comments: bool) -> str:  # expand_wildcards, marking each option
        protected: List[str] = []

        def protect(match: re.Match) -> str:
            protected.append(match.group(0))
            return f"\x00{len(protected) - 1}\x00"
        text = _NAMED_RE.sub(protect, text)

        def pick(match: re.Match) -> str:
            # The second pass runs after comment lines are gone: a list on one draws nothing.
            if skip_comments:
                line = text[text.rfind("\n", 0, match.start()) + 1:]
                if _unmarked(line).lstrip().startswith("#"):
                    return match.group(0)
            return _marked(random.choice([c.strip() for c in match.group(1).split("|")]))
        text = _LIST_RE.sub(pick, text)
        return re.sub("\x00(\\d+)\x00", lambda m: protected[int(m.group(1))], text)

    text = lists(named(prompt), skip_comments=False)
    text = lists(named(text), skip_comments=True)
    text, spans = spans_of_marks(unwrap_slots(_outermost_marks(text)))
    kept = [(m.start(), m.end()) for m in re.finditer(r"\[[^\[\]]+\]", text)]
    kept += [(m.start(), m.end()) for m in re.finditer(r"(?m)^[ \t]*#.*$", text)]
    return text, [sp for sp in spans if sp[1] > sp[0] and text[sp[0]:sp[1]].strip()
                  and not any(a <= sp[0] and sp[1] <= b for a, b in kept)]


_NAMED_RE = re.compile(r"\{\{([^{}]+)\}\}")
_LIST_RE = re.compile(r"\{([^{}]+)\}")


def _unmarked(text: str) -> str:
    return text.replace(_MARK_OPEN, "").replace(_MARK_CLOSE, "")


def _marked(value: str) -> str:
    return f"{_MARK_OPEN}{value}{_MARK_CLOSE}"


def _outermost_marks(text: str) -> str:
    """Only the outermost pair of each nest of marks: a value that drew inside it (a saved
    value with a list of its own, a list option that was a saved value) is one value."""
    out: List[str] = []
    depth = 0
    opened = -1
    for ch in text:
        if ch == _MARK_OPEN:
            depth += 1
            if depth == 1:
                opened = len(out)
                out.append(ch)
        elif ch == _MARK_CLOSE:
            if depth == 1:
                out.append(ch)
            depth = max(0, depth - 1)
        else:
            out.append(ch)
    if depth:  # a mark never closed (a value split by a list's "|"): it marks nothing
        del out[opened]
    return "".join(out)


# --- Ideogram 4 detection (mirrors isIdeogram4 in ToolView.vue) ----------------

def is_ideogram4(model_vendor: Optional[str], model: Optional[str]) -> bool:
    """The Ideogram 4 line, which reads JSON captions: Ideogram 4.0 ("ideogram:4@0")
    and Ideogram 4.6 ("ideogram-v4.6") alike. Both take the same caption of the whole
    image; 4.6 also edits, and an edit (input images present) takes its instruction
    caption instead. That turns on the tool's inputs, not the version."""
    vendor = (model_vendor or "").lower()
    if vendor != "ideogram":
        return False
    m = (model or "").lower()
    return bool(re.search(r"ideogram[\s:_-]*v?4(\b|@|\.0|$)", m)) or "ideogram:4" in m


def is_ideogram46(model_vendor: Optional[str], model: Optional[str]) -> bool:
    """Ideogram 4.6 specifically ("ideogram-v4.6", "Ideogram 4.6"). model_family can't
    tell it from 4.0: it strips version suffixes like "-v4.6"."""
    if not is_ideogram4(model_vendor, model):
        return False
    return bool(re.search(r"ideogram[\s:_-]*v?4[._-]6(\b|@|$)", (model or "").lower()))


# --- LLM steps (mirror improveViaApi / translateViaApi) -------------------------

_VERBATIM_TOKEN_RE = re.compile(r"__VERBATIM_[A-Z]+__")


def _prepare_marked_prompt(
    prompt: str,
    fixed_spans: Optional[Sequence[Sequence[Any]]],
    ref_spans: Sequence[Tuple[int, int]],
    *,
    preserve_h3_structure: bool,
) -> Tuple[str, List[Dict[str, str]], List[str], List[str], List[str]]:
    """Mark fixed spans and standalone input references, extract [verbatim] placeholders,
    and return ``(prompt_with_placeholders, segments, all_values, drawn_values, all_refs)``."""
    from prompt_programs.slots import REFERENCE_RE

    tagged: List[Tuple[int, int, str]] = [
        (int(s[0]), int(s[1]), "fixed") for s in (fixed_spans or [])
    ] + [
        (int(s), int(e), "ref") for s, e in ref_spans
    ]
    out: List[str] = []
    accepted_kinds: List[str] = []
    pos = 0
    for start, end, kind in sorted(tagged, key=lambda item: (item[0], item[1])):
        if start < pos or end <= start or end > len(prompt) or not prompt[start:end].strip():
            log.warning(f"[prompt-pipeline] Skipped a fixed span that does not fit the prompt ({start}, {end})")
            continue
        out += [prompt[pos:start], _MARK_OPEN, prompt[start:end], _MARK_CLOSE]
        accepted_kinds.append(kind)
        pos = end
    out.append(prompt[pos:])
    source = "".join(out) if accepted_kinds else prompt

    prompt_with_placeholders, segments = extract_verbatim(
        source,
        preserve_h3_structure=preserve_h3_structure,
    )
    values = marked_values(prompt_with_placeholders)
    ref_values = [prompt[s:e] for s, e in ref_spans]
    if len(values) == len(accepted_kinds):
        drawn_values = [v for v, kind in zip(values, accepted_kinds) if kind == "fixed"]
    else:
        ref_set = set(ref_values)
        drawn_values = [v for v in values if v not in ref_set]
    all_refs = list(ref_values)
    for dv in drawn_values:
        all_refs.extend(m.group(0) for m in REFERENCE_RE.finditer(dv))
    return prompt_with_placeholders, segments, values, drawn_values, all_refs


def _refs_preserved(text: str, refs: Sequence[str]) -> bool:
    """True when every protected reference tag survives verbatim (CJK-safe substring multiplicity)."""
    return all(text.count(ref) >= count for ref, count in Counter(refs).items())


def _verify_translated_drawn_values(
    candidate: str,
    drawn_values: Sequence[str],
    all_refs: Sequence[str],
) -> Optional[str]:
    """Validate JSON ``{"prompt": "...", "values": {"1": "...", ...}}`` from a combined
    improve+translate fork with drawn values. Returns the unmarked prompt or None."""
    from prompt_programs.slots import REFERENCE_RE
    from routes.prompt_enhancement import _extract_json_object

    try:
        data = json.loads(_extract_json_object(candidate))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    raw_prompt = data.get("prompt")
    raw_values = data.get("values")
    if not isinstance(raw_prompt, str) or not isinstance(raw_values, dict):
        return None
    out_prompt = raw_prompt.replace(_MARK_OPEN, "").replace(_MARK_CLOSE, "").strip()
    if not out_prompt:
        return None

    translated_values: List[str] = []
    for idx, src in enumerate(drawn_values, 1):
        val = raw_values.get(str(idx))
        if not isinstance(val, str):
            return None
        cleaned = val.replace(_MARK_OPEN, "").replace(_MARK_CLOSE, "").strip()
        if not cleaned:
            return None
        src_refs = [m.group(0) for m in REFERENCE_RE.finditer(src)]
        if src_refs and not _refs_preserved(cleaned, src_refs):
            return None
        src_verbatim = _VERBATIM_TOKEN_RE.findall(src)
        if src_verbatim and not _refs_preserved(cleaned, src_verbatim):
            return None
        translated_values.append(cleaned)

    if any(out_prompt.count(tv) < count for tv, count in Counter(translated_values).items()):
        return None
    if all_refs and not _refs_preserved(out_prompt, all_refs):
        return None
    return out_prompt


async def _improve_with_verbatim_protection(
    db,
    prompt: str,
    instructions: Optional[str],
    model: Optional[str],
    is_video: bool,
    is_audio: bool,
    input_image_count: int,
    audio_conditioned: bool,
    media_id: Optional[int],
    h3_task: Optional[str],
    h3_duration: Optional[float],
    h3_media_ids: Optional[List[Optional[int]]],
    h3_reference_manifest: Optional[List[Dict[str, Any]]],
    h3_generate_audio: bool,
    project_id: Optional[int],
    input_media_ids: Optional[List[Optional[int]]] = None,
    input_image_paths: Optional[List[Optional[str]]] = None,
    start_frame_crop_shape: Optional[tuple[float, float]] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    lora_context: Optional[List[Dict[str, Any]]] = None,
    fixed_spans: Optional[Sequence[Sequence[Any]]] = None,
    level: Optional[str] = None,
    outcome: Optional[Dict[str, Any]] = None,
    input_roles: Optional[List[Dict[str, Any]]] = None,
    element_context: Optional[Dict[str, Any]] = None,
    scope_key: Optional[str] = None,
    target_language: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Improve one prompt, keeping [verbatim] text and the values at `fixed_spans`
    ((start, end, ...) in `prompt`) exactly. `level` makes this the per-image
    improver: the "off" level sends the prompt as it is, and a rewrite that
    keeps changing a fixed value is dropped for the prompt as given. `outcome`,
    when passed, records what happened: improved "true", "skipped" or "fallback",
    the length target, and the reason for a fallback."""
    from model_family import model_family
    from routes.prompt_enhancement import (
        ImprovePromptRequest,
        enhancement_mode,
        improve_needed,
        improve_prompt,
        length_target,
    )

    family = model_family(model)
    mode = enhancement_mode(family, is_video=is_video, is_image_edit=input_image_count > 0, is_audio=is_audio)
    report = outcome if outcome is not None else {}
    target = length_target(mode, level, family) if level else None
    report.update(improved="true", target=list(target) if target else None)
    if level and not improve_needed(prompt, mode, level, family):
        log.info(f"[prompt-pipeline] Improve skipped: detail level is off for {mode}")
        report["improved"] = "skipped"
        return prompt
    # The chat model writes it now: the submit's tile says so (prompt_stage).
    from prompt_stage import say
    await say("writing")

    # Input references (<Picture 1>, <image2>) name the model's inputs: kept exactly, like
    # a drawn value. H3 video checks its own tags in the Context-IR.
    ref_spans = [] if h3_task is not None else _reference_spans(prompt, fixed_spans)
    prompt_with_placeholders, segments, values, drawn_values, all_refs = _prepare_marked_prompt(
        prompt,
        fixed_spans,
        ref_spans,
        preserve_h3_structure=(
            h3_task is not None and "integrated_multimodal_description:" in prompt
        ),
    )
    translated_drawn_json = bool(target_language) and bool(drawn_values)

    from prompt_programs import session as fluent_session
    cleaned_scope = fluent_session.normalize_scope_key(scope_key)
    bound_session_id = (
        session_id
        or (
            await fluent_session.live_session_id(cleaned_scope, project_id=project_id, create=True)
            if cleaned_scope
            else None
        )
    )

    failure_reason = "the rewrite did not preserve protected text"
    failure_advice = _DEFAULT_FAILURE_ADVICE
    retry_hint: Optional[str] = None
    span_failures = 0
    for attempt in range(_MAX_LLM_RETRIES):
        if (attempt > 0 or session_id is not None) and cleaned_scope and bound_session_id:
            if not await fluent_session.is_session_live(cleaned_scope, bound_session_id):
                log.info("[prompt-pipeline] Improve retry skipped: Fluent session ended")
                report.update(improved="fallback", reason="the session ended")
                return prompt
        request = ImprovePromptRequest(
            prompt=prompt_with_placeholders,
            instructions=_with_retry_hint(instructions, retry_hint),
            model=model or None,
            is_video=is_video,
            is_audio=is_audio,
            input_image_count=input_image_count,
            audio_conditioned=audio_conditioned,
            media_id=media_id,
            h3_task=h3_task,
            h3_duration=h3_duration,
            h3_media_ids=h3_media_ids or [],
            h3_reference_manifest=h3_reference_manifest or [],
            h3_generate_audio=h3_generate_audio,
            input_media_ids=input_media_ids or [],
            start_frame_crop_shape=start_frame_crop_shape,
            input_image_paths=input_image_paths or [],
            width=width,
            height=height,
            project_id=project_id,
            lora_context=lora_context or [],
            element_context=element_context,
            level=level,
            marked=bool(values),
            input_roles=input_roles,
            scope_key=cleaned_scope,
            target_language=target_language,
            drawn_values=drawn_values if translated_drawn_json else [],
            session_id=bound_session_id,
        )
        from fastapi import HTTPException
        try:
            async with db.async_session_maker() as session:
                candidate = (await improve_prompt(request, session)).improved_prompt
        except fluent_session.StaleSessionError:
            log.info("[prompt-pipeline] Improve aborted: Fluent session ended")
            report.update(improved="fallback", reason="the session ended")
            return prompt
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if exc.status_code == 409 and detail.get("code") == "fluent_session_ended":
                log.info("[prompt-pipeline] Improve aborted: Fluent session ended")
                report.update(improved="fallback", reason="the session ended")
                return prompt
            if (
                exc.status_code == 502
                and detail.get("code") == "prompt_enhancement_failed"
                and "empty" in str(detail.get("message") or "").lower()
            ):
                candidate = ""
            else:
                raise
        json_retry_reminder = (
            'Return ONLY one JSON object {"prompt": "...", "values": {"1": "...", ...}} with every numbered drawn '
            'value translated and included verbatim inside "prompt", keeping all <imageN>/<Picture N> tags and '
            '__VERBATIM_X__ placeholders unchanged.'
        )
        if not candidate.strip():
            failure_reason = "the assistant returned an empty prompt"
            failure_advice = _DEFAULT_FAILURE_ADVICE
            retry_hint = json_retry_reminder if translated_drawn_json else None
            continue
        if values and translated_drawn_json:
            unmarked = _verify_translated_drawn_values(candidate, drawn_values, all_refs)
            if unmarked is None:
                span_failures += 1
                if span_failures > 1 or attempt == _MAX_LLM_RETRIES - 1:
                    reason = "the rewrite changed or dropped a fixed value"
                    log.warning(f"[prompt-pipeline] Improve fallback: {reason}; sending the prompt unimproved")
                    report.update(improved="fallback", reason=reason)
                    return prompt
                log.warning(f"[prompt-pipeline] Improve attempt {attempt + 1}: a fixed value was changed, retrying...")
                retry_hint = (
                    "Your previous reply was not valid JSON or dropped a drawn value or reference tag. "
                    + json_retry_reminder
                )
                continue
            candidate = unmarked
        if h3_task is not None:
            candidate = _h3_drop_text_after_opening_line(candidate, h3_task)
        problem = (
            _h3_context_ir_problem(
                candidate,
                h3_task,
                h3_duration,
                h3_reference_manifest,
                source_prompt=prompt_with_placeholders,
            )
            if h3_task is not None
            else None
        )
        if problem is not None:
            # Structure only: never log prompt or dialogue text.
            log.warning(
                f"[prompt-pipeline] Improve attempt {attempt + 1}: invalid H3 Context-IR "
                f"reason={problem} task={h3_task} {_h3_dialogue_stats(candidate, prompt_with_placeholders)}, "
                "retrying..."
            )
            failure_reason, failure_advice, retry_hint = _H3_PROBLEM_FEEDBACK.get(
                problem, _H3_PROBLEM_FEEDBACK["format"]
            )
            if translated_drawn_json:
                retry_hint = f"{retry_hint} {json_retry_reminder}"
            if problem == "dialogue_missing" and not _h3_source_has_spoken_words(prompt_with_placeholders):
                # Speech asked for with no words given: no rewrite can quote lines that
                # don't exist, so retrying only costs time. Fail now; callers send the
                # prompt as given (_improve_or_as_filled).
                failure_reason, failure_advice = _H3_NO_WORDS_FEEDBACK
                break
            continue
        if values and not translated_drawn_json:
            if target_language:
                plain = candidate.replace(_MARK_OPEN, "").replace(_MARK_CLOSE, "")
                unmarked = plain if (not all_refs or _refs_preserved(plain, all_refs)) else None
            else:
                unmarked = verify_and_unmark(candidate, values)
            if unmarked is None:
                span_failures += 1
                # One retry; then the prompt goes as given, its values intact, only
                # without the added detail.
                if span_failures > 1 or attempt == _MAX_LLM_RETRIES - 1:
                    reason = "the rewrite changed or dropped a fixed value"
                    log.warning(f"[prompt-pipeline] Improve fallback: {reason}; sending the prompt unimproved")
                    report.update(improved="fallback", reason=reason)
                    return prompt
                log.warning(f"[prompt-pipeline] Improve attempt {attempt + 1}: a fixed value was changed, retrying...")
                retry_values = all_refs if target_language else values
                retry_hint = _SPAN_RETRY_HINT + ", ".join(f"{_MARK_OPEN}{v}{_MARK_CLOSE}" for v in retry_values)
                continue
            candidate = unmarked
        if not _image_tags_in_range(candidate, input_image_count, prompt_with_placeholders):
            failure_reason = "the rewrite referenced an image that was not supplied"
            failure_advice, retry_hint = _DEFAULT_FAILURE_ADVICE, None
            log.warning(
                f"[prompt-pipeline] Improve attempt {attempt + 1}: referenced a missing <imageN>, retrying..."
            )
            continue
        if not segments:
            return candidate
        if verify_verbatim_preserved(candidate, segments):
            return restore_verbatim(
                candidate, segments, include_brackets=(h3_task is None)
            )
        log.warning(f"[prompt-pipeline] Improve attempt {attempt + 1}: verbatim placeholders dropped, retrying...")
        failure_reason = "the rewrite did not preserve protected text"
        failure_advice, retry_hint = _DEFAULT_FAILURE_ADVICE, None

    from fastapi import HTTPException

    attempts = attempt + 1
    raise HTTPException(status_code=422, detail={
        "code": "prompt_enhancement_failed",
        "message": f"Prompt enhancement failed after {attempts} attempt{'s' if attempts != 1 else ''}: {failure_reason}. "
                   f"Generation was not started. {failure_advice}",
    })


_DEFAULT_FAILURE_ADVICE = "Retry or check the Tool Screen model in Settings."

_SPAN_RETRY_HINT = (
    "Your previous rewrite changed or dropped a marked value. Copy each of these exactly as given, "
    "marks included, and write around it: "
)

# problem -> (failure reason, advice for whoever wrote the prompt, hint for the
# next enhancement attempt). Reasons and advice are plain language: they reach
# the agent and the person, so they say what to change, not how we checked.
_H3_PROBLEM_FEEDBACK: Dict[str, Tuple[str, str, str]] = {
    "dialogue_changed": (
        "the rewrite kept changing the words of a spoken line",
        "Put each line the character should say in double quotes, written exactly as it should "
        "be spoken, with delivery notes and speaker names outside the quotes. Then retry.",
        "Your previous rewrite altered a spoken line. Copy every supplied line into its "
        "<d>[Language] ...</d> block word for word, adding and removing nothing. Speaker IDs "
        "such as (S1), delivery notes and stage directions go outside the <d> block.",
    ),
    "dialogue_missing": (
        "the rewrite dropped the spoken lines",
        "Put each line the character should say in double quotes, written exactly as it should "
        "be spoken. Then retry.",
        "Your previous rewrite dropped the spoken lines. Every line the user supplied must "
        "appear word for word inside its own <d>[Language] ...</d> block.",
    ),
    "dialogue_invented": (
        "the rewrite kept adding spoken lines that were not asked for",
        "If the character should speak, put the exact words in double quotes. If not, describe "
        "the action without words like says, speaks or asks. Then retry.",
        "Your previous rewrite added spoken words the user did not supply. Use no <d> blocks "
        "and no speaker IDs; describe only visible, nonverbal performance.",
    ),
    "dialogue_over_pinned_speech": (
        "the rewrite kept writing spoken lines over the supplied speech",
        "Describe what the supplied sound is without quoting words: the recording already sets "
        "them. Then retry.",
        "Your previous rewrite wrote spoken lines where the supplied recording already sets the "
        "sound. Keep its role: if someone speaks there on screen, they still talk, so describe who "
        "speaks and their delivery and expression; if it is narration, music, ambience or effects, "
        "describe it as that. Write no new <d> blocks or quoted lines for it.",
    ),
    "missing_references": (
        "the rewrite left out one of the reference inputs",
        "Make sure the prompt says what each reference input is for. Then retry.",
        "Your previous rewrite did not use every reference tag. Use each listed tag at least "
        "once in integrated_multimodal_description.",
    ),
    "format": (
        "the rewrite came back in the wrong layout for this video model",
        "Retry. If it keeps failing, simplify the prompt to one clear shot.",
        "Your previous rewrite did not follow the required layout. Begin with the exact "
        "required opening line for this task, then integrated_multimodal_description:, "
        "overall_soundscape: and non_diegetic_music:, in that order.",
    ),
}


_H3_NO_WORDS_FEEDBACK = (
    "the prompt asks for speech but gives no words to say",
    "Put each line the character should say in double quotes, written exactly as it should "
    "be spoken. Then retry.",
)


def _h3_source_has_spoken_words(source_prompt: str) -> bool:
    """Whether the input supplies actual words to speak: quoted lines, <d> blocks or
    script lines. "She speaks to the camera" asks for speech but supplies none."""
    from routes.prompt_enhancement import _H3_DIALOGUE_BLOCK_RE, _H3_SCRIPT_LINE_RE

    return bool(_SOURCE_QUOTE_RE.search(source_prompt) or _H3_DIALOGUE_BLOCK_RE.search(source_prompt)
                or _H3_SCRIPT_LINE_RE.search(source_prompt))


def _with_retry_hint(instructions: Optional[str], hint: Optional[str]) -> Optional[str]:
    parts = [p for p in ((instructions or "").strip(), hint) if p]
    return "\n\n".join(parts) or None


def _h3_dialogue_stats(candidate: str, source_prompt: str) -> str:
    """Counts for diagnosing dialogue failures without logging any text."""
    blocks = _H3_DIALOGUE_CONTENT_RE.findall(candidate)
    normalized_source = _normalized_h3_dialogue(source_prompt)
    ungrounded = sum(
        1 for block in blocks
        if not (normalized := _normalized_h3_dialogue(block)) or normalized not in normalized_source
    )
    return (
        f"dialogue_blocks={len(blocks)} ungrounded={ungrounded} "
        f"source_quotes={len(_SOURCE_QUOTE_RE.findall(source_prompt))}"
    )


_SOURCE_QUOTE_RE = re.compile(r'["\u201c][^"\u201c\u201d]+["\u201d]')


_IMAGE_TAG_RE = re.compile(r"<image(\d+)>", re.IGNORECASE)


def _image_tags_in_range(prompt: str, input_image_count: int, source_prompt: str) -> bool:
    """Reject invented positional <imageN> tags (Qwen-Image-2.1) that point past
    the inputs. Tags the user wrote themselves pass through untouched."""
    user_tags = {int(n) for n in _IMAGE_TAG_RE.findall(source_prompt)}
    return all(
        1 <= int(n) <= input_image_count or int(n) in user_tags
        for n in _IMAGE_TAG_RE.findall(prompt)
    )


def _valid_h3_context_ir(
    prompt: str,
    task: str,
    duration: Optional[float],
    reference_manifest: Optional[List[Dict[str, Any]]] = None,
    *,
    source_prompt: Optional[str] = None,
) -> bool:
    return _h3_context_ir_problem(
        prompt, task, duration, reference_manifest, source_prompt=source_prompt
    ) is None


_H3_OPENING_LINE_TASKS = {"i2va", "fl2va", "l2va"}


def _h3_drop_text_after_opening_line(prompt: str, task: str) -> str:
    """Keep only the opening line before integrated_multimodal_description:.

    The H3 layout allows nothing between the two; whatever lands there is the
    model copying its own instructions, so drop it rather than send it to H3."""
    if task not in _H3_OPENING_LINE_TASKS:
        return prompt
    stripped = prompt.strip()
    opening, _, rest = stripped.partition("\n")
    field = rest.find("integrated_multimodal_description:")
    if field < 0 or not rest[:field].strip():
        return prompt
    return f"{opening.rstrip()}\n\n{rest[field:]}"


def _h3_context_ir_problem(
    prompt: str,
    task: str,
    duration: Optional[float],
    reference_manifest: Optional[List[Dict[str, Any]]] = None,
    *,
    source_prompt: Optional[str] = None,
) -> Optional[str]:
    """Cheap structural guardrail for the official H3 Base prompt schema.

    Returns None when valid, else a key of _H3_PROBLEM_FEEDBACK."""
    fields = (
        "integrated_multimodal_description:",
        "overall_soundscape:",
        "non_diegetic_music:",
    )
    positions = [prompt.find(field) for field in fields]
    if positions[0] < 0 or positions != sorted(positions):
        return "format"
    if source_prompt is not None:
        dialogue_problem = _h3_dialogue_problem(prompt, source_prompt, reference_manifest)
        if dialogue_problem:
            return dialogue_problem
    stripped = prompt.strip()
    if task == "t2va":
        return None if stripped.startswith(fields[0]) else "format"
    if task == "ref2va":
        if not stripped.startswith(fields[0]):
            return "format"
        return None if all(
            f"<{item.get('label')}>" in stripped
            for item in (reference_manifest or [])
            if item.get("label")
        ) else "missing_references"
    if task == "i2va":
        return None if stripped.startswith(
            "For the target video, at 0.00 seconds into the target video, <Picture 1> "
            "(from [Shot 1]) is fully referenced."
        ) else "format"
    end_time = f"{max(0.0, float(duration or 0.0)):.2f}-second mark"
    if task == "fl2va":
        return None if (
            stripped.startswith("How the reference pictures align with the target video —")
            and "Picture 1 (from Shot 1)" in stripped
            and "Picture 2 (from Shot " in stripped
            and end_time in stripped
            and "Shot N" not in stripped
        ) else "format"
    if task == "l2va":
        return None if (
            stripped.startswith("How the reference pictures align with the target video —")
            and "<Picture 1> (from [Shot " in stripped
            and end_time in stripped
            and "Shot N" not in stripped
        ) else "format"
    return "format"


_H3_DIALOGUE_CONTENT_RE = re.compile(r"<d>(.*?)</d>", re.IGNORECASE | re.DOTALL)
_H3_DIALOGUE_CONTROL_RE = re.compile(
    r"(?:^\s*\[[^\[\]\n]+\]\s*|</?(?:scenetrans|cutoff)>|</?d>)",
    re.IGNORECASE,
)


def _normalized_h3_dialogue(value: str) -> str:
    value = _H3_DIALOGUE_CONTROL_RE.sub(" ", value)
    return " ".join(re.findall(r"\w+", value.lower(), flags=re.UNICODE))


def _h3_dialogue_is_grounded(candidate: str, source_prompt: str) -> bool:
    return _h3_dialogue_problem(candidate, source_prompt) is None


def _h3_dialogue_problem(
    candidate: str,
    source_prompt: str,
    reference_manifest: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Reject H3 dialogue that is absent from or adds words to the user input.

    With speech pinned as sound, the recording carries the words: leaving lines
    out is right, and any line written must still come from the user."""
    from routes.prompt_enhancement import _h3_input_has_dialogue, _h3_pinned_sound

    blocks = _H3_DIALOGUE_CONTENT_RE.findall(candidate)
    speech_pinned = bool(_h3_pinned_sound(reference_manifest))
    if not _h3_input_has_dialogue(source_prompt):
        if not blocks:
            return None
        return "dialogue_over_pinned_speech" if speech_pinned else "dialogue_invented"
    if not blocks:
        return None if speech_pinned else "dialogue_missing"

    normalized_source = _normalized_h3_dialogue(source_prompt)
    grounded = all(
        bool(normalized := _normalized_h3_dialogue(block))
        and normalized in normalized_source
        for block in blocks
    )
    if grounded:
        return None
    return "dialogue_over_pinned_speech" if speech_pinned else "dialogue_changed"


async def _translate_with_verbatim_protection(
    prompt: str,
    language_code: str,
    project_id: Optional[int] = None,
    *,
    scope_key: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    from fastapi import HTTPException
    from prompt_programs import session as fluent_session
    from routes.prompt_enhancement import (
        PROMPT_LANGUAGE_ENGLISH_BY_CODE,
        TranslatePromptRequest,
        translate_prompt,
    )

    target = PROMPT_LANGUAGE_ENGLISH_BY_CODE.get(language_code)
    if not target:
        return prompt  # unknown code — nothing to do

    prompt_with_placeholders, segments = extract_verbatim(prompt)
    cleaned_scope = fluent_session.normalize_scope_key(scope_key)
    bound_session_id = (
        session_id
        or (
            await fluent_session.live_session_id(cleaned_scope, project_id=project_id, create=True)
            if cleaned_scope
            else None
        )
    )

    for attempt in range(_MAX_LLM_RETRIES):
        if (attempt > 0 or session_id is not None) and cleaned_scope and bound_session_id:
            if not await fluent_session.is_session_live(cleaned_scope, bound_session_id):
                log.info("[prompt-pipeline] Translate retry skipped: Fluent session ended")
                return prompt
        request = TranslatePromptRequest(
            prompt=prompt_with_placeholders,
            target_language=target,
            project_id=project_id,
            scope_key=cleaned_scope,
            session_id=bound_session_id,
        )
        try:
            candidate = (await translate_prompt(request)).translated_prompt
        except fluent_session.StaleSessionError:
            log.info("[prompt-pipeline] Translate aborted: Fluent session ended")
            return prompt
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if exc.status_code == 409 and detail.get("code") == "fluent_session_ended":
                log.info("[prompt-pipeline] Translate aborted: Fluent session ended")
                return prompt
            raise
        if not (candidate or "").strip():
            log.warning(f"[prompt-pipeline] Translate attempt {attempt + 1}: empty reply, retrying...")
            continue
        if not segments:
            return candidate
        if verify_verbatim_preserved(candidate, segments):
            return restore_verbatim(candidate, segments)
        log.warning(f"[prompt-pipeline] Translate attempt {attempt + 1}: verbatim placeholders dropped, retrying...")

    log.warning("[prompt-pipeline] All translate retries returned empty or dropped verbatim text, using untranslated prompt")
    return prompt


def _restore_verbatim_in_json(obj: Any, segments: List[Dict[str, str]]) -> Any:
    if isinstance(obj, str):
        out = obj
        for segment in segments:
            out = out.replace(segment["placeholder"], segment["original"])
        return out
    if isinstance(obj, list):
        return [_restore_verbatim_in_json(item, segments) for item in obj]
    if isinstance(obj, dict):
        return {
            (_restore_verbatim_in_json(k, segments) if isinstance(k, str) else k): _restore_verbatim_in_json(v, segments)
            for k, v in obj.items()
        }
    return obj


def _collect_json_strings(obj: Any, out: List[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            _collect_json_strings(item, out)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_json_strings(v, out)


def _collect_text_element_values(parsed: Any, out: List[str]) -> None:
    """Collect rendered ``text`` strings strictly from Ideogram's ``elements`` list."""
    if not isinstance(parsed, dict):
        return
    comp = parsed.get("compositional_deconstruction")
    elements = comp.get("elements") if isinstance(comp, dict) else parsed.get("elements")
    if not isinstance(elements, list):
        return
    for item in elements:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            out.append(item["text"])


_LETTERING_QUOTE_PAIRS: Dict[str, str] = {
    '"': '"',
    "'": "'",
    "“": "”",
    "‘": "’",
    "«": "»",
    "‹": "›",
    "「": "」",
    "『": "』",
    "„": "“",
}
_OPEN_QUOTES_RE = re.escape("".join(_LETTERING_QUOTE_PAIRS.keys()))
_CLOSE_QUOTES_RE = re.escape("".join(dict.fromkeys(_LETTERING_QUOTE_PAIRS.values())))
_ALL_QUOTES_RE = re.escape(
    "".join(dict.fromkeys("".join(_LETTERING_QUOTE_PAIRS.keys()) + "".join(_LETTERING_QUOTE_PAIRS.values())))
)

_LETTERING_TEXT_NOUNS = r"(?:words?|text|phrase|title|slogan|headline|caption|lettering|message|copy)"
_LETTERING_VERB_CUE_RE = re.compile(
    r"(?i)(?:\b(?:saying|says|reads?|reading|titled|labeled|labelled|written|printed|inscribed|"
    r"engraved|stenciled|spelled|spells|spelling|"
    r"indique|indiquant|affiche|affichant|dit|disant|porte|portant|inscrit|"
    r"dice|diciendo|muestra|mostrando|indica|indicando|zeigt|sagt|steht)\b"
    rf"(?:\s+(?:out|as|with|in|(?:(?:the|an?)\s+)?{_LETTERING_TEXT_NOUNS}))?"
    r"|(?:写着|寫著|写有|寫有|写道|寫道|显示着?|顯示著?|标着|標著|标有|標有|印着|印著|印有|刻着|刻著|刻有|"
    r"文字为|文字為|字样为|字樣為|書かれた|書いてある|書かれている|記された|表示された|表示されている|"
    r"적힌|쓰인|적혀\s*있는|쓰여\s*있는|표시된|표시하는))"
    rf"\s*[:：=\-–—]?\s*[{_OPEN_QUOTES_RE}]?\s*$"
)
_LETTERING_NOUN_CUE_RE = re.compile(
    r"(?i)(?:\b(?:sign|neon(?:\s+sign)?|banner|poster|headline|caption|slogan|logo|billboard|"
    r"marqu(?:ee|e)s?|plaque|chalkboard|blackboard|menu|badge|wording|lettering|subtitle|"
    r"title|text|words?|phrase|message|copy|panneau|pancarte|enseigne|écriteau|letrero|cartel|"
    r"rótulo|schild|plakat|insegna|cartello|placa)\b|(?:看板|標識|標示|招牌|标牌|표지판|간판)(?:上(?:面)?(?:的)?)?)"
    r"(?:\s+(?:(?:that|which)\s+)?(?:with|reading|reads?|saying|says|displays?|displaying|"
    r"shows?|showing|bears?|bearing|features?|featuring|indique|affiche|dit|dice|muestra|zeigt|steht)"
    rf"(?:\s+(?:(?:the|an?)\s+)?{_LETTERING_TEXT_NOUNS}\b)?)?"
    rf"\s*[:：=\-–—]?\s*[{_OPEN_QUOTES_RE}]?\s*$"
)
_LETTERING_AFTER_NOUN_CUE = (
    rf"\s*(?:[:：=]|[{_OPEN_QUOTES_RE}]"
    r"|(?:(?:that|which|qui|que|das|der|die|che)\s+)?"
    r"(?:saying|says|reads?|reading|displays?|displaying|shows?|showing|bears?|bearing|"
    r"features?|featuring|titled|labeled|labelled|written|printed|inscribed|engraved|"
    r"stenciled|spelled|spells|spelling|indique|indiquant|affiche|affichant|dit|disant|"
    r"porte|portant|inscrit|dice|diciendo|muestra|mostrando|indica|indicando|zeigt|sagt|steht)\b"
    rf"|with\s+(?:(?:(?:the|an?)\s+)?{_LETTERING_TEXT_NOUNS}\b|__VERBATIM_|[{_OPEN_QUOTES_RE}])"
    r")"
)
_LETTERING_SUFFIX_RE = re.compile(
    rf"^\s*(?:[{_CLOSE_QUOTES_RE}]\s*)?(?:"
    rf"(?:neon\s+sign|neon(?!\s+sign\b)|sign|banner|poster|headline|caption|slogan|logo|billboard|"
    rf"marqu(?:ee|e)s?|plaque|label|badge|wording|lettering|subtitle|title|text)\b(?!{_LETTERING_AFTER_NOUN_CUE})"
    r"|(?:など)?と(?:書かれた|書いてある|書かれている|書かれ|書いて|記された|記してある|記されている|記され|"
    r"表示された|表示されている|表示され|印刷された|印刷されている|刻まれた|刻まれている|入った|入っている)"
    r"|という(?:文字|字|看板|標識|標示|サイン|ポスター|ロゴ|見出し|テキスト)"
    r"|(?:이라고|라고|으로|로)?\s*(?:적힌|적혀\s*있는|적혀\s*있다|쓰인|쓰여\s*있는|쓰여\s*있다|"
    r"써\s*있는|써\s*있다|표시된|표시되어\s*있는|표시되어\s*있다|새겨진|인쇄된)"
    r"|(?:표지판|간판|배너|포스터)(?!에\s)|(?:문구|글자|글씨|로고|제목)"
    r"|的(?:字样|字樣|文字|标语|標語)"
    r")",
    re.I,
)


_LETTERING_WORD_CONJ = (
    r"\b(?:and|or|et|ou|y|e|o|u|und|oder|en|of|och|eller|og|ja|tai|i|lub|albo|ve|veya|и|или)\b"
    r"|(?:および|及び|または|或いは|或者|또는|と|や|和|与|及|或|과|와|및)"
)
_LETTERING_CHAIN_SEP_RE = re.compile(
    rf"\s*[{_ALL_QUOTES_RE}]*\s*(?:[,、，]?\s*(?:{_LETTERING_WORD_CONJ})|/|・|&|\+)\s*[{_ALL_QUOTES_RE}]*\s*",
    re.I,
)
_LETTERING_COMMA_SEP_RE = re.compile(rf"\s*[{_ALL_QUOTES_RE}]*\s*[,、，]\s*[{_ALL_QUOTES_RE}]*\s*")


_INCH_DIM_FOLLOW_RE = re.compile(r"[xX×]\s*\d")
_QUOTE_CLOSE_AFTER_S_RE = re.compile(
    r"\s+(?:with|without|above|below|over|under|near|beside|behind|between|"
    r"in|on|at|by|from|into|onto|against|around|through|outside|inside|"
    r"across|along|beneath|beyond|toward|towards|upon|during|before|after|"
    r"that|which|where|while|when|featuring|hanging|mounted|painted|carved|"
    r"printed|glowing|lit|set|placed|standing|resting|surrounded)(?=\s|$|[.,;!?])",
    re.I,
)


def _is_numeric_unit_char(ch: str) -> bool:
    return ch.isnumeric() and not ch.isalpha()


def _is_inline_apostrophe(text: str, pos: int) -> bool:
    """Whether ``text[pos]`` is an intra-word contraction/possessive apostrophe (e.g. ``Joe's``)."""
    return (
        pos > 0
        and pos + 1 < len(text)
        and text[pos - 1].isalnum()
        and text[pos + 1].isalnum()
    )


def _is_inline_dimension_inch(text: str, pos: int) -> bool:
    """Whether ``text[pos]`` is a mid-dimension inch mark like the first quote in ``8"x10"``."""
    return (
        pos > 0
        and _is_numeric_unit_char(text[pos - 1])
        and bool(_INCH_DIM_FOLLOW_RE.match(text, pos + 1))
    )


def _is_ambiguous_embedded_mark(text: str, pos: int, close_q: str) -> bool:
    """Whether ``text[pos]`` could be either a closing quote or an embedded plural possessive
    (``teachers' lounge``) / inch mark (``10" plaque``, ``measuring 10"``)."""
    if pos <= 0:
        return False
    if close_q == '"':
        return _is_numeric_unit_char(text[pos - 1])
    if close_q in {"'", "’"}:
        if pos + 1 >= len(text) or not text[pos + 1].isspace():
            return False
        if text[pos - 1].lower() != "s":
            return False
        return not _QUOTE_CLOSE_AFTER_S_RE.match(text, pos + 1)
    return False


def _looks_like_opening_quote(text: str, pos: int) -> bool:
    """Whether ``text[pos]`` looks like the start of a new quoted span rather than a closing quote."""
    n = len(text)
    if pos + 1 >= n or text[pos + 1].isspace():
        return False
    return pos == 0 or text[pos - 1].isspace() or text[pos - 1] in "([{:=—–-/"


def _has_later_unambiguous_close(text: str, pos: int, open_q: str, close_q: str) -> bool:
    """Whether a later *unambiguous* closing ``close_q`` exists on the same line before any new
    opening quote. Later ambiguous marks (another ``s' `` or ``10" ``) do not count as proof."""
    n = len(text)
    k = pos + 1
    while k < n and text[k] != "\n":
        if open_q != close_q and text[k] == open_q:
            return False
        if text[k] == close_q:
            if close_q in {"'", "’"} and _is_inline_apostrophe(text, k):
                k += 1
                continue
            if close_q == '"' and _is_inline_dimension_inch(text, k):
                k += 1
                continue
            if _looks_like_opening_quote(text, k):
                return False
            if _is_ambiguous_embedded_mark(text, k, close_q):
                k += 1
                continue
            return True
        k += 1
    return False


def _quoted_spans(text: str) -> List[Tuple[int, int]]:
    """Return ``(inner_start, inner_end)`` spans enclosed by matched quote pairs on one line,
    ignoring apostrophes, plural possessives (e.g. ``teachers' lounge``), and numeric foot/inch
    marks (e.g. ``6'``, ``8"``, ``8"x10"``)."""
    spans: List[Tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        close_q = _LETTERING_QUOTE_PAIRS.get(ch)
        if close_q is None:
            i += 1
            continue
        if ch in {"'", "‘", "’"} and i > 0 and text[i - 1].isalnum():
            i += 1
            continue
        if ch == '"' and i > 0 and _is_numeric_unit_char(text[i - 1]):
            i += 1
            continue
        j = i + 1
        found = -1
        while j < n and text[j] != "\n":
            if text[j] == close_q:
                if close_q in {"'", "’"} and _is_inline_apostrophe(text, j):
                    j += 1
                    continue
                if close_q == '"' and _is_inline_dimension_inch(text, j):
                    j += 1
                    continue
                if (
                    _is_ambiguous_embedded_mark(text, j, close_q)
                    and _has_later_unambiguous_close(text, j, ch, close_q)
                ):
                    j += 1
                    continue
                found = j
                break
            j += 1
        if found >= 0:
            spans.append((i + 1, found))
            i = found + 1
        else:
            i += 1
    return spans


def _lettering_placeholders(source_prompt: str, segments: List[Dict[str, str]]) -> List[str]:
    """Identify verbatim placeholders that represent rendered lettering/sign copy in ``source_prompt``.

    A placeholder counts as lettering when it sits inside a quoted span (e.g. ``"Welcome [PARIS]!"``),
    directly preceded (since the previous placeholder or clause boundary) by a lettering verb/noun
    cue (e.g. 'sign saying ...', 'sign that displays ...'), immediately followed by a lettering noun
    or verb-final cue (e.g. 'a red [STOP] sign', '看板に[入口]と書いてある'), or part of a coordinated
    list connected to a lettering placeholder (e.g. 'saying [OPEN] and [CLOSED]', 'displays [OPEN],
    [CLOSED], and [EXIT]', or '看板に[入口]、[出口]および[閉鎖]と書いてある'). Bare comma-separated
    clauses without a closing conjunction (e.g. 'displays [OPEN], [a blue doorway] behind it') and
    spatial prepositions ('above'/'below') do not chain lettering onto nearby physical objects.
    """
    if not source_prompt:
        return []
    positions: List[Tuple[int, int, str]] = []
    for seg in segments:
        ph = seg["placeholder"]
        idx = source_prompt.find(ph)
        if idx >= 0:
            positions.append((idx, idx + len(ph), ph))
    positions.sort()
    quoted_spans = _quoted_spans(source_prompt)
    is_lettering = [False] * len(positions)
    prev_end = 0
    for idx, (start, end, _ph) in enumerate(positions):
        local_prefix = re.split(r"[.!?\n,;、，；。！？]", source_prompt[prev_end:start])[-1]
        suffix = source_prompt[end:]
        is_quoted = any(q_start <= start and end <= q_end for q_start, q_end in quoted_spans)
        if (
            is_quoted
            or _LETTERING_VERB_CUE_RE.search(local_prefix)
            or _LETTERING_NOUN_CUE_RE.search(local_prefix)
            or _LETTERING_SUFFIX_RE.search(suffix)
        ):
            is_lettering[idx] = True
        prev_end = end

    # Forward pass: extend each lettering item across coordinated lists (direct conjunctions
    # or comma-separated serial lists closed by an explicit conjunction like ", and" / ", or").
    comma_bridge: List[int] = []
    in_lettering_run = False
    for idx in range(len(positions)):
        if is_lettering[idx]:
            if in_lettering_run and comma_bridge:
                between = source_prompt[positions[idx - 1][1]:positions[idx][0]]
                if _LETTERING_CHAIN_SEP_RE.fullmatch(between):
                    for bridged in comma_bridge:
                        is_lettering[bridged] = True
                    comma_bridge.clear()
                elif not _LETTERING_COMMA_SEP_RE.fullmatch(between):
                    comma_bridge.clear()
            else:
                comma_bridge.clear()
            in_lettering_run = True
            continue
        if not in_lettering_run:
            continue
        between = source_prompt[positions[idx - 1][1]:positions[idx][0]]
        if _LETTERING_CHAIN_SEP_RE.fullmatch(between):
            for bridged in comma_bridge:
                is_lettering[bridged] = True
            is_lettering[idx] = True
            comma_bridge.clear()
        elif _LETTERING_COMMA_SEP_RE.fullmatch(between):
            comma_bridge.append(idx)
        else:
            in_lettering_run = False
            comma_bridge.clear()

    # Backward pass: extend suffix-cued lettering items (e.g. SOV Japanese/Korean
    # '看板に[入口]、[出口]および[閉鎖]と書いてある。' or '[OPEN], [CLOSED], and [EXIT] sign')
    # back across their coordinated list. Only crosses commas once anchored by an explicit
    # conjunction so bare comma-separated clauses never falsely chain.
    in_lettering_run = False
    conj_anchored = False
    for idx in range(len(positions) - 1, -1, -1):
        if is_lettering[idx]:
            if in_lettering_run:
                between = source_prompt[positions[idx][1]:positions[idx + 1][0]]
                if _LETTERING_CHAIN_SEP_RE.fullmatch(between):
                    conj_anchored = True
                elif not _LETTERING_COMMA_SEP_RE.fullmatch(between):
                    conj_anchored = False
            else:
                conj_anchored = False
            in_lettering_run = True
            continue
        if not in_lettering_run:
            continue
        between = source_prompt[positions[idx][1]:positions[idx + 1][0]]
        if _LETTERING_CHAIN_SEP_RE.fullmatch(between):
            is_lettering[idx] = True
            conj_anchored = True
        elif conj_anchored and _LETTERING_COMMA_SEP_RE.fullmatch(between):
            is_lettering[idx] = True
        else:
            in_lettering_run = False
            conj_anchored = False

    return [positions[i][2] for i in range(len(positions)) if is_lettering[i]]


def _quoted_instruction_text(caption: Any) -> List[str]:
    """The quoted spans in an instruction caption's instruction descs: where the text it
    renders goes (high_level_instruction only summarizes)."""
    if not isinstance(caption, dict):
        return []
    quoted: List[str] = []
    for key, entries in caption.items():
        if key == "high_level_instruction" or not isinstance(entries, list):
            continue
        for entry in entries:
            desc = entry.get("desc") if isinstance(entry, dict) else None
            if isinstance(desc, str):
                quoted.extend(desc[start:end] for start, end in _quoted_spans(desc))
    return quoted


def _ideogram_json_preserves_verbatim(
    parsed: Any,
    segments: List[Dict[str, str]],
    source_prompt: str = "",
) -> bool:
    """Verify verbatim placeholders survived inside parsed Ideogram JSON string values:
    1. Every verbatim placeholder must survive inside the parsed JSON string values.
    2. Every identified lettering placeholder from ``source_prompt`` must appear in a rendered
       ``type == 'text'`` element's ``text`` field (rejecting outputs with zero text elements or
       lettering tucked only into object descriptions). An instruction caption (an edit) has
       no text elements: it quotes the text it renders in its instructions' descs, so each
       lettering placeholder must sit inside quotes in one of those.
    """
    if not isinstance(parsed, dict):
        return False
    all_strings: List[str] = []
    _collect_json_strings(parsed, all_strings)
    if not all(any(seg["placeholder"] in s for s in all_strings) for seg in segments):
        return False
    lettering = _lettering_placeholders(source_prompt, segments)
    if "instruction_caption" in parsed:
        quoted = _quoted_instruction_text(parsed["instruction_caption"])
        return all(any(ph in q for q in quoted) for ph in lettering)
    text_fields: List[str] = []
    _collect_text_element_values(parsed, text_fields)
    if lettering and not all(any(ph in tf for tf in text_fields) for ph in lettering):
        return False
    return True


async def _to_ideogram_json(
    prompt: str,
    width: Optional[int],
    height: Optional[int],
    project_id: Optional[int] = None,
    *,
    scope_key: Optional[str] = None,
    target_language: Optional[str] = None,
    session_id: Optional[str] = None,
    db=None,
    input_image_count: int = 0,
    input_media_ids: Optional[List[Optional[int]]] = None,
    input_image_paths: Optional[List[Optional[str]]] = None,
    edit_at_resolution: bool = False,
    references_only: bool = False,
    element_context: Optional[Dict[str, Any]] = None,
) -> str:
    """The prompt as Ideogram JSON: a caption of the whole image, or with input images
    (an Ideogram 4.6 edit) an instruction caption, written seeing the references
    (loaded through `db`). An edit is drawn on image 1's shape, or on width x height
    when `edit_at_resolution` is set."""
    from fastapi import HTTPException
    from prompt_programs import session as fluent_session
    from routes.prompt_enhancement import (
        IdeogramJsonRequest,
        _looks_like_ideogram_json,
        _serialize_instruction_caption,
        prompt_to_ideogram_json,
    )

    protect_verbatim = bool(target_language) and not _looks_like_ideogram_json(prompt)
    prompt_to_send, segments = extract_verbatim(prompt) if protect_verbatim else (prompt, [])
    cleaned_scope = fluent_session.normalize_scope_key(scope_key)
    bound_session_id = (
        session_id
        or (
            await fluent_session.live_session_id(cleaned_scope, project_id=project_id, create=True)
            if cleaned_scope
            else None
        )
    )
    attempts = _MAX_LLM_RETRIES if segments else 1
    for attempt in range(attempts):
        if (attempt > 0 or session_id is not None) and cleaned_scope and bound_session_id:
            if not await fluent_session.is_session_live(cleaned_scope, bound_session_id):
                raise HTTPException(
                    status_code=409,
                    detail={"code": "fluent_session_ended", "message": "Fluent session ended before Ideogram JSON retry."},
                )
        request = IdeogramJsonRequest(
            prompt=prompt_to_send,
            width=width or None,
            height=height or None,
            project_id=project_id,
            scope_key=cleaned_scope,
            target_language=target_language,
            session_id=bound_session_id,
            input_image_count=max(0, int(input_image_count or 0)),
            input_media_ids=input_media_ids or [],
            input_image_paths=input_image_paths or [],
            edit_at_resolution=bool(edit_at_resolution),
            references_only=bool(references_only),
            element_context=element_context,
        )
        if request.input_image_count and db is not None:
            async with db.async_session_maker() as session:
                candidate = (await prompt_to_ideogram_json(request, session)).json_prompt
        else:
            candidate = (await prompt_to_ideogram_json(request)).json_prompt
        if not segments:
            return candidate
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            parsed = None
        if _ideogram_json_preserves_verbatim(parsed, segments, source_prompt=prompt_to_send):
            restored = _restore_verbatim_in_json(parsed, segments)
            if "instruction_caption" in restored:
                return _serialize_instruction_caption(restored)
            return json.dumps(restored, ensure_ascii=False, indent=2)
        log.warning(
            f"[prompt-pipeline] Ideogram JSON attempt {attempt + 1}: verbatim placeholders missing from rendered text, retrying..."
        )
    raise HTTPException(
        status_code=502,
        detail="Ideogram JSON dropped protected verbatim text.",
    )


# --- Orchestration (mirrors submitJobAsync steps 1-3 + applyJsonMode) -----------

def _profile_wildcards_and_segments(profile_id: Optional[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    if not profile_id:
        return [], []
    try:
        from config import get_settings
        settings = get_settings()
        wildcards = [
            {"name": w.name, "values": list(w.values or [])}
            for w in settings.get_wildcards_for_profile(profile_id)
        ]
        segments = [
            {"name": s.name, "content": s.content or ""}
            for s in settings.get_prompt_segments_for_profile(profile_id)
        ]
        return wildcards, segments
    except Exception as e:
        log.warning(f"[prompt-pipeline] Could not load wildcards for profile {profile_id}: {e}")
        return [], []


def prompt_sources_signature(
    wildcards: List[Dict[str, Any]],
    segments: List[Dict[str, Any]],
) -> str:
    """Stable signature shared with usePromptPreloader.ts for preload validation."""
    normalized_wildcards = sorted(
        (
            {
                "name": str(w.get("name", "")).lower(),
                "values": list(w.get("values") or []),
            }
            for w in wildcards
        ),
        key=lambda item: item["name"],
    )
    normalized_segments = sorted(
        (
            {
                "name": str(s.get("name", "")).lower(),
                "content": s.get("content") or "",
            }
            for s in segments
        ),
        key=lambda item: item["name"],
    )
    return json.dumps(
        {"wildcards": normalized_wildcards, "segments": normalized_segments},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _normalized_optional_string(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _validated_prompt_preload(
    prompt_preload: Optional[Dict[str, Any]],
    *,
    prompt: str,
    instructions: Optional[str],
    model: Optional[str],
    is_video: bool,
    is_audio: bool,
    input_image_count: int,
    audio_conditioned: bool,
    source_signature: str,
    lora_signature: str = "",
    level: Optional[str] = None,
) -> Optional[str]:
    if not isinstance(prompt_preload, dict):
        return None

    try:
        if prompt_preload.get("originalPrompt") != prompt:
            return None
        if prompt_preload.get("promptSourcesSignature") != source_signature:
            return None
        if (prompt_preload.get("loraContextSignature") or "") != lora_signature:
            return None
        if _normalized_optional_string(prompt_preload.get("instructions")) != _normalized_optional_string(instructions):
            return None
        if _normalized_optional_string(prompt_preload.get("model")) != _normalized_optional_string(model):
            return None
        if bool(prompt_preload.get("isVideo")) != bool(is_video):
            return None
        if bool(prompt_preload.get("isAudio")) != bool(is_audio):
            return None
        if int(prompt_preload.get("inputImageCount") or 0) != int(input_image_count or 0):
            return None
        if bool(prompt_preload.get("audioConditioned")) != bool(audio_conditioned):
            return None
    except (TypeError, ValueError):
        return None

    processed_prompt = prompt_preload.get("processedPrompt")
    improved_prompt = prompt_preload.get("improvedPrompt")
    if not isinstance(processed_prompt, str) or not processed_prompt.strip():
        return None
    if not isinstance(improved_prompt, str) or not improved_prompt.strip():
        return None
    # The per-image improver may return a prompt that needs nothing unchanged.
    if not level and " ".join(improved_prompt.split()) == " ".join(processed_prompt.split()):
        return None
    return improved_prompt


async def _improve_or_as_filled(level: Optional[str], outcome: Optional[Dict[str, Any]],
                                db, prompt: str, **kwargs: Any) -> str:
    """Improve. A bad reply never stops a run: the prompt goes as given and `outcome`
    records the fallback and its reason. The per-image improver (`level` set: Fluent and
    Direct) also degrades when the chat model is unreachable or not set up; classic
    Improve still fails for those, since they fail every model feature."""
    try:
        return await _improve_with_verbatim_protection(db, prompt, level=level, outcome=outcome, **kwargs)
    except Exception as e:
        reason = _unusable_reply_reason(e)
        if not level and reason is None:
            raise
        log.warning(f"[prompt-pipeline] Improve failed; sending the prompt as given: {str(e)[:200]}")
        if outcome is not None:
            outcome.update(improved="fallback", reason=reason or "the improver failed")
        return prompt


def _is_model_reply_failure(exc: Exception) -> bool:
    """A bad or missing model reply: invalid output, provider error, or timeout.

    Optional finishing stages (translation, Ideogram JSON) degrade to the
    user's own words on these instead of failing the run.
    """
    import asyncio

    from fastapi import HTTPException

    if isinstance(exc, asyncio.TimeoutError):
        return True
    return isinstance(exc, HTTPException) and exc.status_code in (502, 504)


def _is_fluent_session_ended(exc: Exception) -> bool:
    """True when a scoped Fluent fork aborted because its bound tab session ended."""
    from fastapi import HTTPException
    from prompt_programs import session as fluent_session

    if isinstance(exc, fluent_session.StaleSessionError):
        return True
    if isinstance(exc, HTTPException) and exc.status_code == 409:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return detail.get("code") == "fluent_session_ended"
    return False


def _unusable_reply_reason(exc: Exception) -> Optional[str]:
    """Why the assistant's reply couldn't be used, or None when the failure was not a
    reply at all (no model set up, provider down, out of credit)."""
    detail = getattr(exc, "detail", None)
    if not isinstance(detail, dict) or detail.get("code") != "prompt_enhancement_failed":
        return None
    message = str(detail.get("message") or "")
    # "... after 3 attempts: <reason>. Generation was not started. ..." or the
    # improver's own "The tool assistant returned ... . Generation was not started."
    head = message.split(". Generation was not started")[0]
    reason = head.split(": ", 1)[1] if ": " in head else head
    reason = reason.strip().rstrip(".")
    return (reason[:1].lower() + reason[1:]) if reason else "the rewrite couldn't be used"


def _is_llm_unconfigured_error(exc: Exception) -> bool:
    """True only for the strict "no LLM source configured at all" failure.

    Used only by optional translation. Enabled enhancement always propagates
    missing-model errors so the original prompt cannot bypass enhancement.
    """
    from fastapi import HTTPException

    from llm_resolver import LLMNotConfiguredError

    if isinstance(exc, HTTPException):
        detail = exc.detail
        return isinstance(detail, dict) and detail.get("code") == "llm_not_configured"
    return isinstance(exc, LLMNotConfiguredError) and exc.code == "llm_not_configured"


async def run_prompt_pipeline(
    db,
    prompt: str,
    prompt_options: Optional[Dict[str, Any]],
    *,
    model: Optional[str] = None,
    model_vendor: Optional[str] = None,
    is_video: bool = False,
    is_audio: bool = False,
    input_image_count: int = 0,
    audio_conditioned: bool = False,
    media_id: Optional[int] = None,
    h3_task: Optional[str] = None,
    h3_duration: Optional[float] = None,
    h3_media_ids: Optional[List[Optional[int]]] = None,
    h3_reference_manifest: Optional[List[Dict[str, Any]]] = None,
    h3_generate_audio: bool = True,
    input_media_ids: Optional[List[Optional[int]]] = None,
    input_image_paths: Optional[List[Optional[str]]] = None,
    start_frame_crop_shape: Optional[tuple[float, float]] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    edit_at_resolution: bool = False,
    references_only: bool = False,
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    prompt_preload: Optional[Dict[str, Any]] = None,
    lora_context: Optional[List[Dict[str, Any]]] = None,
    fixed_spans: Optional[Sequence[Sequence[Any]]] = None,
    level: Optional[str] = None,
    outcome: Optional[Dict[str, Any]] = None,
    input_roles: Optional[List[Dict[str, Any]]] = None,
    element_context: Optional[Dict[str, Any]] = None,
    scope_key: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Run the full generate-time pipeline on a prompt, server-side.

    `prompt_options` is the raw PromptOptions shape the editor persists
    ({autoImprove: {enabled, instructions}, translate: {enabled, language}});
    absent/disabled options skip the LLM steps, but final processing
    (comments/verbatim and any LLM-introduced wildcards) ALWAYS runs — same
    as an interactive submit.
    A rewrite that can't be used (empty, unchanged, failed validation) sends the
    prompt as given and records why in `outcome`; failures that aren't a reply (no
    model set up, provider errors) propagate so the caller fails the step.
    `input_roles`: what each input image is for, decided once for the submit from the
    prompt as typed (input_roles.roles_for_submit); the improver asks itself without.
    `fixed_spans`, `level` and `outcome` are for the per-image improver; see
    _improve_with_verbatim_protection. The spans index `prompt` as given. The
    per-image improver never fails the run (_improve_or_as_filled).
    When `scope_key` (or `prompt_options["fluentScopeKey"]`) is set, generation-time
    improve, translate, and Ideogram JSON stages run as ephemeral throwaway forks off
    the tab's Fluent scoped chat, and improve+translate or translate+Ideogram-JSON
    combine into a single fork.
    """
    if not prompt:
        return prompt

    options = prompt_options or {}
    # Raw: sent exactly as typed. No wildcards, comments or brackets are touched,
    # for prompts another stage (a downstream wildcard node, say) will process.
    if options.get("raw"):
        return prompt
    auto_improve = options.get("autoImprove") or {}
    translate = options.get("translate") or {}
    from prompt_programs.session import normalize_scope_key
    from routes.prompt_enhancement import PROMPT_LANGUAGE_ENGLISH_BY_CODE

    effective_scope_key = normalize_scope_key(
        scope_key if scope_key is not None else options.get("fluentScopeKey")
    )

    enhance_on = bool(auto_improve.get("enabled"))
    ideogram_json_mode = enhance_on and (
        auto_improve.get("mode") == "ideogram-json"
        or is_ideogram4(model_vendor, model)
    )
    translate_lang = translate.get("language") if translate.get("enabled") else None
    translate_target = PROMPT_LANGUAGE_ENGLISH_BY_CODE.get(translate_lang) if translate_lang else None
    wants_translate = bool(translate_target) and h3_task is None
    # A prompt that is already Ideogram's JSON (a caption reused from an earlier image)
    # goes on intact: list syntax ({a|b}) would read its {...} objects as lists and
    # strip their braces, leaving JSON nobody can read.
    from routes.prompt_enhancement import _looks_like_ideogram_json
    keep_json = (
        is_ideogram4(model_vendor, model) or auto_improve.get("mode") == "ideogram-json"
    ) and _looks_like_ideogram_json(prompt)

    wildcards, segments = _profile_wildcards_and_segments(profile_id)
    source_signature = prompt_sources_signature(wildcards, segments)
    instructions = (auto_improve.get("instructions") or "").strip() or None

    preloaded_improved: Optional[str] = None
    # A preload was enhanced without seeing the inputs, so it can't stand in for
    # a pass that is shown them (H3 frames, Qwen-Image-2.1 references).
    sees_inputs = (
        h3_task is not None
        or any(m is not None for m in (input_media_ids or []))
        or any(input_image_paths or [])
    )
    # A preload never saw the attached elements' instructions or a scoped Fluent session.
    if enhance_on and not ideogram_json_mode and not sees_inputs and not element_context and not effective_scope_key:
        preloaded_improved = _validated_prompt_preload(
            prompt_preload,
            prompt=prompt,
            instructions=instructions,
            model=model,
            is_video=is_video,
            is_audio=is_audio,
            input_image_count=input_image_count,
            audio_conditioned=audio_conditioned,
            source_signature=source_signature,
            lora_signature=lora_context_signature(lora_context),
            level=level,
        )

    spans = fixed_spans
    if preloaded_improved is not None:
        log.debug("[prompt-pipeline] Using preloaded prompt enhancement")
        processed = preloaded_improved
        if outcome is not None:
            outcome["improved"] = "true"
    elif keep_json:
        processed = prompt
        spans = None
    elif fixed_spans:
        # Resolving wildcards moves text, so the values travel as marks and are
        # located again afterwards.
        processed, spans = spans_of_marks(
            resolve_wildcards_for_llm(mark_values(prompt, fixed_spans), wildcards, segments))
    else:
        processed = resolve_wildcards_for_llm(prompt, wildcards, segments)

    # 2) Enhance (text styles only; Ideogram JSON runs post-resolve).
    # When scoped to a Fluent session and translation is also requested, combine
    # improve + translate into ONE throwaway fork off the parent chat.
    combine_improve_translate = bool(effective_scope_key) and wants_translate
    translated_already = False
    enhance_step_active = enhance_on and not ideogram_json_mode and preloaded_improved is None
    if enhance_step_active and level == "off":
        from model_family import model_family
        from routes.prompt_enhancement import enhancement_mode, improve_needed
        _fam = model_family(model)
        _mode = enhancement_mode(_fam, is_video=is_video, is_image_edit=input_image_count > 0, is_audio=is_audio)
        enhance_step_active = improve_needed(processed, _mode, level, _fam)

    pipeline_session_id: Optional[str] = session_id if effective_scope_key else None
    if not pipeline_session_id and effective_scope_key and (enhance_step_active or wants_translate or ideogram_json_mode):
        from prompt_programs import session as fluent_session
        pipeline_session_id = await fluent_session.live_session_id(
            effective_scope_key, project_id=project_id, create=True
        )

    model_wrote = preloaded_improved is not None
    if enhance_on and not ideogram_json_mode and preloaded_improved is None:
        improve_state = outcome if outcome is not None else {}
        improve_session_kwargs: Dict[str, Any] = {}
        if pipeline_session_id:
            improve_session_kwargs["session_id"] = pipeline_session_id
        processed = await _improve_or_as_filled(
            level,
            improve_state,
            db,
            processed,
            instructions=instructions,
            model=model,
            is_video=is_video,
            is_audio=is_audio,
            input_image_count=input_image_count,
            audio_conditioned=audio_conditioned,
            media_id=media_id,
            h3_task=h3_task,
            h3_duration=h3_duration,
            h3_media_ids=h3_media_ids,
            h3_reference_manifest=h3_reference_manifest,
            h3_generate_audio=h3_generate_audio,
            input_media_ids=input_media_ids,
            start_frame_crop_shape=start_frame_crop_shape,
            input_image_paths=input_image_paths,
            width=width,
            height=height,
            project_id=project_id,
            lora_context=lora_context,
            fixed_spans=spans,
            input_roles=input_roles,
            element_context=element_context,
            scope_key=effective_scope_key,
            target_language=translate_target if combine_improve_translate else None,
            **improve_session_kwargs,
        )
        model_wrote = improve_state.get("improved") == "true"
        if combine_improve_translate and model_wrote:
            translated_already = True

    # 3) Translate.
    # H3 Base's Context-IR field names and prose must remain English; the H3
    # enhancer itself preserves dialogue/lyrics and visible text in their source
    # language. A generic translation pass would corrupt that required schema.
    # With Ideogram JSON, translation is folded into the caption writer in step 5
    # (a throwaway fork when scoped to a Fluent session) instead of running twice,
    # so the writer gets [verbatim] text protected and its lettering is checked.
    combine_json_translate = ideogram_json_mode and wants_translate
    if wants_translate and not translated_already and not combine_json_translate:
        try:
            from prompt_stage import say
            await say("writing")
            translate_kwargs: Dict[str, Any] = {"scope_key": effective_scope_key} if effective_scope_key else {}
            if pipeline_session_id:
                translate_kwargs["session_id"] = pipeline_session_id
            processed = await _translate_with_verbatim_protection(
                processed, translate_lang, project_id, **translate_kwargs
            )
        except Exception as e:
            if _is_llm_unconfigured_error(e):
                log.info("[prompt-pipeline] No LLM configured; skipping translation")
            elif _is_model_reply_failure(e) or _is_fluent_session_ended(e):
                log.warning(f"[prompt-pipeline] Translation failed; sending the untranslated prompt: {str(e)[:200]}")
            else:
                raise

    # 4) Final cleanup: comments, verbatim, and any wildcard syntax introduced
    # by the LLM. Keep [verbatim] boundaries intact when Step 5 runs a combined
    # translate + Ideogram JSON pass (so both conversion and its fallback
    # translator protect exact lettering).
    if not (keep_json and _looks_like_ideogram_json(processed)):
        processed = process_final_prompt(
            processed,
            wildcards,
            segments,
            preserve_brackets=(h3_task is not None or combine_json_translate),
        )

    # A LoRA may do little without its trigger. When the improver wrote the prompt it
    # was told the triggers and worked them in (a phrase in its own words, so there is
    # nothing to check for); otherwise all we can do is put them at the front.
    # Structured formats have no safe place to prepend.
    if enhance_on and not model_wrote and not ideogram_json_mode and h3_task is None:
        processed = prepend_missing_triggers(processed, lora_context)

    # 5) Ideogram JSON — on the fully resolved prompt (last step).
    if ideogram_json_mode:
        from prompt_stage import say
        await say("writing")
        try:
            json_kwargs: Dict[str, Any] = {}
            if effective_scope_key:
                json_kwargs["scope_key"] = effective_scope_key
            if combine_json_translate:
                json_kwargs["target_language"] = translate_target
            if pipeline_session_id:
                json_kwargs["session_id"] = pipeline_session_id
            if input_image_count > 0:
                # An edit (Ideogram 4.6): written as its instruction caption, seeing the references.
                json_kwargs.update(
                    db=db,
                    input_image_count=input_image_count,
                    input_media_ids=input_media_ids,
                    input_image_paths=input_image_paths,
                    edit_at_resolution=bool(edit_at_resolution),
                    references_only=bool(references_only),
                    element_context=element_context,
                )
            processed = await _to_ideogram_json(
                processed,
                width,
                height,
                project_id,
                **json_kwargs,
            )
        except Exception as e:
            if _is_fluent_session_ended(e):
                log.info("[prompt-pipeline] Ideogram JSON aborted: Fluent session ended; sending prompt as text")
                if combine_json_translate:
                    processed = unwrap_verbatim(processed)
            elif not _is_model_reply_failure(e):
                raise
            else:
                log.warning(f"[prompt-pipeline] Ideogram JSON failed; sending the prompt as text: {str(e)[:200]}")
                if combine_json_translate:
                    try:
                        translate_kwargs = {"scope_key": effective_scope_key} if effective_scope_key else {}
                        if pipeline_session_id:
                            translate_kwargs["session_id"] = pipeline_session_id
                        processed = await _translate_with_verbatim_protection(
                            processed, translate_lang, project_id, **translate_kwargs
                        )
                    except Exception as te:
                        if not (_is_llm_unconfigured_error(te) or _is_model_reply_failure(te) or _is_fluent_session_ended(te)):
                            raise
                        log.warning(f"[prompt-pipeline] Fallback translation after Ideogram JSON failure failed: {str(te)[:200]}")
                    if not _looks_like_ideogram_json(processed):
                        processed = unwrap_verbatim(processed)

    return processed
