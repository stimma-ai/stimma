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
     convert the fully-resolved prompt to structured JSON (final step).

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
    vendor = (model_vendor or "").lower()
    if vendor != "ideogram":
        return False
    m = (model or "").lower()
    return bool(re.search(r"ideogram[\s:_-]*v?4(\b|@|\.0|$)", m)) or "ideogram:4" in m


# --- LLM steps (mirror improveViaApi / translateViaApi) -------------------------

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
    spans = list(fixed_spans or []) + ([] if h3_task is not None else _reference_spans(prompt, fixed_spans))
    source = mark_values(prompt, spans) if spans else prompt
    prompt_with_placeholders, segments = extract_verbatim(
        source,
        preserve_h3_structure=(
            h3_task is not None and "integrated_multimodal_description:" in source
        ),
    )
    values = marked_values(prompt_with_placeholders)

    failure_reason = "the rewrite did not preserve protected text"
    failure_advice = _DEFAULT_FAILURE_ADVICE
    retry_hint: Optional[str] = None
    span_failures = 0
    for attempt in range(_MAX_LLM_RETRIES):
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
        )
        async with db.async_session_maker() as session:
            candidate = (await improve_prompt(request, session)).improved_prompt
        if not candidate.strip():
            failure_reason = "the assistant returned an empty prompt"
            failure_advice, retry_hint = _DEFAULT_FAILURE_ADVICE, None
            continue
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
            if problem == "dialogue_missing" and not _h3_source_has_spoken_words(prompt_with_placeholders):
                # Speech asked for with no words given: no rewrite can quote lines that
                # don't exist, so retrying only costs time. Fail now; callers send the
                # prompt as given (_improve_or_as_filled).
                failure_reason, failure_advice = _H3_NO_WORDS_FEEDBACK
                break
            continue
        if not _image_tags_in_range(candidate, input_image_count, prompt_with_placeholders):
            failure_reason = "the rewrite referenced an image that was not supplied"
            failure_advice, retry_hint = _DEFAULT_FAILURE_ADVICE, None
            log.warning(
                f"[prompt-pipeline] Improve attempt {attempt + 1}: referenced a missing <imageN>, retrying..."
            )
            continue
        if values:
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
                retry_hint = _SPAN_RETRY_HINT + ", ".join(f"{_MARK_OPEN}{v}{_MARK_CLOSE}" for v in values)
                continue
            candidate = unmarked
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
    prompt: str, language_code: str, project_id: Optional[int] = None
) -> str:
    from routes.prompt_enhancement import (
        PROMPT_LANGUAGE_ENGLISH_BY_CODE,
        TranslatePromptRequest,
        translate_prompt,
    )

    target = PROMPT_LANGUAGE_ENGLISH_BY_CODE.get(language_code)
    if not target:
        return prompt  # unknown code — nothing to do

    prompt_with_placeholders, segments = extract_verbatim(prompt)

    for attempt in range(_MAX_LLM_RETRIES):
        request = TranslatePromptRequest(
            prompt=prompt_with_placeholders,
            target_language=target,
            project_id=project_id,
        )
        candidate = (await translate_prompt(request)).translated_prompt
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


async def _to_ideogram_json(
    prompt: str,
    width: Optional[int],
    height: Optional[int],
    project_id: Optional[int] = None,
) -> str:
    from routes.prompt_enhancement import IdeogramJsonRequest, prompt_to_ideogram_json

    request = IdeogramJsonRequest(
        prompt=prompt, width=width or None, height=height or None, project_id=project_id
    )
    return (await prompt_to_ideogram_json(request)).json_prompt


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
    profile_id: Optional[str] = None,
    project_id: Optional[int] = None,
    prompt_preload: Optional[Dict[str, Any]] = None,
    lora_context: Optional[List[Dict[str, Any]]] = None,
    fixed_spans: Optional[Sequence[Sequence[Any]]] = None,
    level: Optional[str] = None,
    outcome: Optional[Dict[str, Any]] = None,
    input_roles: Optional[List[Dict[str, Any]]] = None,
    element_context: Optional[Dict[str, Any]] = None,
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

    enhance_on = bool(auto_improve.get("enabled"))
    ideogram_json_mode = enhance_on and (
        auto_improve.get("mode") == "ideogram-json"
        or is_ideogram4(model_vendor, model)
    )

    wildcards, segments = _profile_wildcards_and_segments(profile_id)
    source_signature = prompt_sources_signature(wildcards, segments)
    instructions = (auto_improve.get("instructions") or "").strip() or None

    preloaded_improved: Optional[str] = None
    # A preload was enhanced without seeing the inputs, so it can't stand in for
    # a pass that is shown them (H3 frames, Qwen-Image-2.1 references).
    sees_inputs = h3_task is not None or any(m is not None for m in (input_media_ids or []))
    # A preload never saw the attached elements' instructions.
    if enhance_on and not ideogram_json_mode and not sees_inputs and not element_context:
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
    elif fixed_spans:
        # Resolving wildcards moves text, so the values travel as marks and are
        # located again afterwards.
        processed, spans = spans_of_marks(
            resolve_wildcards_for_llm(mark_values(prompt, fixed_spans), wildcards, segments))
    else:
        processed = resolve_wildcards_for_llm(prompt, wildcards, segments)

    # 2) Enhance (text styles only; Ideogram JSON runs post-resolve).
    if enhance_on and not ideogram_json_mode and preloaded_improved is None:
        processed = await _improve_or_as_filled(
            level,
            outcome,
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
        )

    # 3) Translate.
    # H3 Base's Context-IR field names and prose must remain English; the H3
    # enhancer itself preserves dialogue/lyrics and visible text in their source
    # language. A generic translation pass would corrupt that required schema.
    if translate.get("enabled") and translate.get("language") and h3_task is None:
        try:
            from prompt_stage import say
            await say("writing")
            processed = await _translate_with_verbatim_protection(
                processed, translate["language"], project_id
            )
        except Exception as e:
            if _is_llm_unconfigured_error(e):
                log.info("[prompt-pipeline] No LLM configured; skipping translation")
            elif _is_model_reply_failure(e):
                log.warning(f"[prompt-pipeline] Translation failed; sending the untranslated prompt: {str(e)[:200]}")
            else:
                raise

    # 4) Final cleanup: comments, verbatim, and any wildcard syntax introduced
    # by the LLM.
    processed = process_final_prompt(
        processed, wildcards, segments, preserve_brackets=(h3_task is not None)
    )

    # A LoRA may do little without its trigger, and the rewrite or translation
    # can lose it. Structured formats have no safe place to prepend.
    if enhance_on and not ideogram_json_mode and h3_task is None:
        processed = prepend_missing_triggers(processed, lora_context)

    # 5) Ideogram JSON — on the fully resolved prompt (last step).
    if ideogram_json_mode:
        from prompt_stage import say
        await say("writing")
        try:
            processed = await _to_ideogram_json(processed, width, height, project_id)
        except Exception as e:
            if not _is_model_reply_failure(e):
                raise
            log.warning(f"[prompt-pipeline] Ideogram JSON failed; sending the prompt as text: {str(e)[:200]}")

    return processed
