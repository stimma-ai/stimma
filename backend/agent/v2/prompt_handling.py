"""How an agent's prompt reaches the image model.

The prompt box's syntax (``{a|b}``, ``{{name}}``, ``[exact text]``, ``<slots>``, ``#``
lines) is a person's tool for typing prompts. An agent's prompt is text for the model, and
those characters may be the model's own: ``[sighs]`` directs a speech model, ``[Verse]``
a music one.

* By default the prompt goes out exactly as the agent wrote it. ``enhance_prompt``
  omitted rewrites only for models with their own prompt format, True rewrites for any
  model, False never rewrites. A rewrite reads the prompt as plain text too.
* ``vary=True`` is the one switch that turns the syntax on, as the person's Fluent
  handling: the prompt's ``<slots>`` and ``{a|b}`` lists are read once, with the same
  program cache as Tool View, and each image draws its own choices, then has its prompt
  written for the model at the detail level ``enhance_prompt`` gives. ``keep_choices``
  are the person's chosen values and ``draw_seed`` the person's *Same draws*. Tools whose
  prompt can't be varied refuse it, before anything is generated.
* A prompt taken from an earlier result as a person typed it (``params_from``, see
  ``source_prompt_for_new_input``) keeps the meaning it had for them: ``typed``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.logging import get_logger

log = get_logger(__name__)


# Model-facing text. Plain words, no feature names: weak local models read these too.
VARY_DOC = (
    "Give each image its own fresh choices from this prompt. Put angle brackets around each "
    "part that should change from image to image, as <young woman> or <pet>: options are "
    "found for it within its words. Write your own options as {a|b|c}. {{name}} fills one of "
    "the user's saved lists, and [exact words] are kept as they are without the brackets. "
    "Lines starting with # are notes for choosing and writing; they never reach the image "
    "model. Choices are "
    "made to fit together, and the result lists what each image got. Calls never wait for "
    "the options: a part whose options aren't ready yet goes in as its own words, and later "
    "images vary it. "
    "Without vary none of this applies: every character of the prompt is sent."
)
KEEP_CHOICES_DOC = (
    "Only with vary. Hold choices from an earlier result while the rest vary: a choice's "
    "name mapped to one value to always use, or to a list of values to choose among. Copy "
    "names and values from that result's choices."
)
DRAW_SEED_DOC = (
    "Only with vary. Repeat an earlier result's choices: pass its draw_seed with the same "
    "prompt. It is separate from seed: the same draw_seed with a new seed keeps the "
    "choices and changes the picture; the same seed without a draw_seed keeps the picture's "
    "randomness and changes the choices."
)
ENHANCE_DOC = (
    "Rewrite the prompt for the selected model before generating. Omit for the default: "
    "on for models with their own prompt format, off otherwise. False sends your prompt "
    "exactly as written; true rewrites for any model. With vary, each image's prompt is rewritten after its "
    "choices are made, keeping them word for word: true writes it fuller, omitted writes it "
    "in the model's format, false sends your wording with the choices filled in."
)

UNCHECKED_NOTE = (
    "These choices weren't checked to fit together: the check wasn't available. "
    "Later calls are checked once it is."
)

CANT_VARY = (
    "vary doesn't work with this tool and these inputs. Write out each prompt you want and "
    "make one call per prompt, without vary. Nothing was generated."
)

_NAMED = re.compile(r"\{\{([^{}]+)\}\}")


class PromptHandlingError(ValueError):
    """A prompt the call can't send as asked. The message says what to change."""


@dataclass
class PromptRequest:
    """What the caller asked for. ``enhance`` is True, False or "auto" (omitted).
    ``typed``: the prompt is a person's, as typed in the prompt box, so its syntax counts."""

    enhance: Any = "auto"
    vary: bool = False
    keep_choices: Optional[Dict[str, Any]] = None
    draw_seed: Optional[int] = None
    typed: bool = False


@dataclass
class PreparedPrompt:
    params: Dict[str, Any]
    note: Optional[str] = None
    choices: Optional[Dict[str, Any]] = None
    draw_seed: Optional[int] = None
    notes: List[str] = field(default_factory=list)


def coerce_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return bool(value)


def coerce_draw_seed(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        seed = int(value)
    except (TypeError, ValueError):
        raise PromptHandlingError(
            f"draw_seed must be a whole number from an earlier result, got {value!r}. Nothing was generated."
        ) from None
    if seed < 0:
        return None
    return seed


def coerce_keep_choices(value: Any) -> Optional[Dict[str, Any]]:
    if value is None or value == {}:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, dict):
        raise PromptHandlingError(
            "keep_choices must map a choice's name to a value (or a list of values), "
            'for example {"outfit": "a red raincoat"}. Nothing was generated.'
        )
    return value


def request_from(kwargs: Dict[str, Any], enhance: Any) -> PromptRequest:
    """Pop vary / keep_choices / draw_seed out of a tool call's keyword arguments."""
    return PromptRequest(
        enhance=enhance,
        vary=coerce_bool(kwargs.pop("vary", False)),
        keep_choices=coerce_keep_choices(kwargs.pop("keep_choices", None)),
        draw_seed=coerce_draw_seed(kwargs.pop("draw_seed", None)),
    )


def _is_json_prompt(prompt: str) -> bool:
    text = prompt.strip()
    if not text or text[0] not in "{[":
        return False
    try:
        return isinstance(json.loads(text), (dict, list))
    except ValueError:
        return False


def _prompt_box_changes(prompt: str, *, keeps_brackets: bool) -> bool:
    """Whether the prompt box would send this text differently from how it stands."""
    from prompt_programs.slots import unwrap_slots
    return (
        "{" in prompt
        or ("[" in prompt and not keeps_brackets)
        or any(line.lstrip().startswith("#") for line in prompt.split("\n"))
        or unwrap_slots(prompt) != prompt
    )


def unknown_names(prompt: str, profile_id: Optional[str]) -> List[str]:
    """{{name}}s outside # lines that aren't a saved list or segment (Tool View's check)."""
    from prompt_pipeline import _profile_wildcards_and_segments

    kept = "\n".join(line for line in prompt.split("\n") if not line.lstrip().startswith("#"))
    names = [m.group(1).strip() for m in _NAMED.finditer(kept)]
    if not names:
        return []
    wildcards, segments = _profile_wildcards_and_segments(profile_id)
    known = {str(w.get("name", "")).lower() for w in wildcards} | {str(s.get("name", "")).lower() for s in segments}
    out: List[str] = []
    for n in names:
        if n and n.lower() not in known and n not in out:
            out.append(n)
    return out


def _unknown_name_error(name: str) -> PromptHandlingError:
    return PromptHandlingError(
        f"{{{{{name}}}}} isn't one of your saved lists. Write its options as {{a|b|c}}, "
        f"or write it as <{name}> with vary=True for options to be found. Nothing was generated."
    )


def _prompt_metadata(written: str, enhanced: bool, **extra: Any) -> Dict[str, Any]:
    # The shape Tool View records, so Generation details and Use in Tool View read an
    # agent's image as they read a person's.
    return {"original_prompt": written, "auto_improve_enabled": bool(enhanced), **extra}


def _literal_metadata(prompt: str, enhanced: bool, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """For a prompt sent, or rewritten, as plain text. ``literal`` tells later reads that
    its brackets and braces aren't syntax. Sent as it stands, it opens in Tool View as Raw
    when the prompt box would otherwise change it."""
    keeps_brackets = ctx["mode"] in ("audio", "minimax-h3")
    raw = not enhanced and not _is_json_prompt(prompt) and _prompt_box_changes(prompt, keeps_brackets=keeps_brackets)
    return _prompt_metadata(prompt, enhanced, literal=True, **({"prompt_way": "raw"} if raw else {}))


def _structured(ctx_mode: str, prompt: str) -> bool:
    return ctx_mode == "minimax-h3" or _is_json_prompt(prompt)


def choices_of(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The visible choices a run drew, {choice: value}, from its recorded draws."""
    if not isinstance(record, dict):
        return None
    out: Dict[str, Any] = {}
    for d in record.get("draws") or []:
        if not isinstance(d, dict) or d.get("hidden") or not d.get("id"):
            continue
        out[str(d["id"])] = d.get("value")
    return out


def choices_line(choices: Optional[Dict[str, Any]], draw_seed: Optional[int]) -> Optional[str]:
    """`choices: outfit = … · age = … (draw_seed N)`, for receipts and results."""
    if draw_seed is None and not choices:
        return None
    body = " · ".join(f"{k} = {v}" for k, v in (choices or {}).items()) or "none"
    tail = f"  (draw_seed {draw_seed})" if draw_seed is not None else ""
    return f"choices: {body}{tail}"


def _detail_level(enhance: Any, format_model: bool) -> str:
    """Under vary: True is High, False is Yours, omitted is Medium for models with
    their own prompt format and Yours otherwise."""
    if enhance is True:
        return "expand"
    if enhance is False:
        return "off"
    if enhance == "fill":  # an image's own Medium, when varying from it
        return "fill"
    return "fill" if format_model else "off"


def _auto_improve(level: str) -> Dict[str, Any]:
    if level == "off":
        return {"enabled": False}
    return {"enabled": True, "level": level}


def _prepare_failure(exc: Exception) -> PromptHandlingError:
    detail = getattr(exc, "detail", None)
    code = detail.get("code") if isinstance(detail, dict) else None
    message = detail.get("message") if isinstance(detail, dict) else (detail or str(exc))
    reason = str(message or exc).removeprefix("Generation was not started: ").strip().rstrip(".")
    if code == "llm_not_configured":
        reason = "no chat model is set up in Settings"
    return PromptHandlingError(
        f"The prompt couldn't be prepared for varied choices: {reason}. Nothing was generated. "
        "Try again, or generate without vary."
    )


async def prepare_prompt(
    job_params: Dict[str, Any],
    *,
    tool_id: str,
    task_type: Optional[str],
    request: PromptRequest,
    project_id: Optional[int],
) -> PreparedPrompt:
    """The job's parameters with its prompt handled as asked, plus what to tell the agent.

    Raises PromptHandlingError (plain, fixable words) when nothing should be generated;
    a failed rewrite raises ValueError with the message the agent has always seen.
    """
    prompt = job_params.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        if request.vary:
            raise PromptHandlingError("vary needs a prompt with parts to vary. Nothing was generated.")
        return PreparedPrompt(job_params)
    if not request.vary and (request.keep_choices or request.draw_seed is not None):
        raise PromptHandlingError(
            "keep_choices and draw_seed only work with vary=True. Pass vary=True to vary the rest, "
            "or leave them out. Nothing was generated."
        )

    from core.profile_context import get_current_profile
    from routes.generation import keyframe_audio_media_ids, native_prompt_format, prompt_enhance_context

    profile_id = get_current_profile()
    ctx = prompt_enhance_context(job_params, tool_id, task_type, None,
                                 await keyframe_audio_media_ids(job_params, profile_id))
    format_label = native_prompt_format(tool_id, task_type)
    structured = _structured(ctx["mode"], prompt)

    # Structured formats, edits and audio: their prompt can't be drawn from. A speech
    # tool's prompt is the script itself, so nothing stands in for it.
    if request.vary and not ctx["program_supported"]:
        raise PromptHandlingError(CANT_VARY)

    # vary, and a prompt as a person typed it, are where the syntax counts, and nothing
    # fills a {{name}} that isn't saved.
    if (request.vary or request.typed) and not structured:
        missing = unknown_names(prompt, profile_id)
        if missing:
            raise _unknown_name_error(missing[0])

    if request.vary:
        return await _vary(job_params, prompt, format_model=format_label is not None,
                           tool_id=tool_id, task_type=task_type, request=request, project_id=project_id)

    enhance = request.enhance
    if enhance == "fill":
        enhance = "auto"
    if enhance is True or (enhance == "auto" and format_label is not None):
        return await _enhance(job_params, prompt, ctx=ctx, tool_id=tool_id, task_type=task_type,
                              project_id=project_id, target=format_label, typed=request.typed)

    updated = dict(job_params)
    if request.typed:
        # A person's prompt, sent as their Direct would send it.
        if not structured:
            from prompt_pipeline import run_prompt_pipeline
            updated["prompt"] = await run_prompt_pipeline(None, prompt, None, profile_id=profile_id,
                                                          project_id=project_id, is_audio=ctx["mode"] == "audio")
        updated["prompt_metadata"] = _prompt_metadata(prompt, False)
    else:
        updated["prompt_metadata"] = _literal_metadata(prompt, False, ctx)
    return PreparedPrompt(updated)


async def _enhance(job_params: Dict[str, Any], prompt: str, *, ctx: Dict[str, Any], tool_id: str,
                   task_type: Optional[str], project_id: Optional[int], target: Optional[str],
                   typed: bool) -> PreparedPrompt:
    """The classic per-image rewrite (Tool View's Enhance)."""
    from routes.generation import enhance_tool_prompt

    def metadata(enhanced: bool) -> Dict[str, Any]:
        return _prompt_metadata(prompt, enhanced) if typed else _literal_metadata(prompt, enhanced, ctx)

    outcome: Dict[str, Any] = {}
    try:
        enhanced = await enhance_tool_prompt(job_params, tool_id=tool_id, task_type=task_type,
                                             project_id=project_id, outcome=outcome, literal=not typed)
    except Exception as e:
        log.warning(f"[prompt_handling] Prompt enhancement failed for {tool_id}: {e}")
        detail = getattr(e, "detail", None)
        message = detail.get("message") if isinstance(detail, dict) else detail
        if isinstance(detail, dict) and detail.get("code") == "llm_provider_error":
            # run_code returns exception text to the agent. Keep the structured
            # provider fields visible there as well as in the HTTP response.
            metadata = detail.get("upstream_metadata") or {}
            if metadata:
                message = f"{message} Provider error fields: {json.dumps(metadata, ensure_ascii=False)}"
        raise ValueError(
            f"Prompt enhancement failed: {message or str(e)}. No generation was started."
        ) from e
    enhanced = dict(enhanced)
    if outcome.get("improved") == "fallback":
        # A rewrite that couldn't be used never stops the run: the prompt went as written.
        enhanced["prompt_metadata"] = metadata(False)
        reason = outcome.get("reason") or "the rewrite couldn't be used"
        return PreparedPrompt(enhanced, note=f"Prompt enhancement was skipped ({reason}), "
                                             "so your prompt was sent as written.")
    enhanced["prompt_metadata"] = metadata(True)
    note = None
    if enhanced.get("prompt") != prompt:
        note = (f"Your prompt was rewritten for {target or 'this model'} before generating. "
                "The result includes the exact prompt sent.")
    return PreparedPrompt(enhanced, note=note)


async def _vary(job_params: Dict[str, Any], prompt: str, *, format_model: bool,
                tool_id: str, task_type: Optional[str], request: PromptRequest,
                project_id: Optional[int]) -> PreparedPrompt:
    from fastapi import HTTPException
    from prompt_programs.choices import UnknownChoiceError
    from routes.generation import _apply_generation_prompt_pipeline

    level = _detail_level(request.enhance, format_model)
    program: Dict[str, Any] = {"enabled": True}
    if request.keep_choices:
        program["keep_choices"] = request.keep_choices
    if request.draw_seed is not None:
        program["draw_seed"] = request.draw_seed
    # The submit Tool View sends in Fluent: the LoRA choices explicit and on.
    prompt_options = {"program": program, "autoImprove": _auto_improve(level),
                      "loraTriggers": True, "loraNotes": True}
    try:
        updated = await _apply_generation_prompt_pipeline(
            dict(job_params), tool_id=tool_id, task_type=task_type, prompt_options=prompt_options,
            prompt_preload=None, project_id=project_id,
        )
    except UnknownChoiceError as e:
        raise PromptHandlingError(f"{e} Nothing was generated.") from None
    except HTTPException as e:
        raise _prepare_failure(e) from None
    except Exception as e:
        from llm_resolver import LLMNotConfiguredError, LLMUnavailableError
        if isinstance(e, (LLMNotConfiguredError, LLMUnavailableError)):
            raise _prepare_failure(e) from None
        raise
    record = updated.get("prompt_program")
    updated["prompt_metadata"] = _prompt_metadata(prompt, level != "off")
    seed = record.get("draw_seed") if isinstance(record, dict) else None
    return PreparedPrompt(updated, note=unchecked_note(record), choices=choices_of(record), draw_seed=seed)


def unchecked_note(record: Optional[Dict[str, Any]]) -> Optional[str]:
    """A line for the result when the run's choices shipped without the fit check
    (neither the judge nor the chat model standing in for it was available); None when they were checked, or needed no
    check (a draw with one choice has nothing to fit together: skipped "one part")."""
    from prompt_programs.fix import SKIPPED_ALONE
    fix = record.get("fix") if isinstance(record, dict) else None
    if not isinstance(fix, dict) or not fix.get("skipped") or fix.get("skipped") == SKIPPED_ALONE:
        return None
    return UNCHECKED_NOTE


def _first_input(value: Any) -> Any:
    first = value[0] if isinstance(value, (list, tuple)) and value else value
    return getattr(first, "media_id", None) or first


async def source_prompt_for_new_input(session, media_id: Any, input_images: Any) -> Optional[Dict[str, Any]]:
    """For params_from onto a different input image (a new start frame, say): the
    source's prompt as it was written, rewritten again against the new image, when the
    source's prompt was rewritten for its own image. Its rewrite describes that image's
    people and place, which the new image would morph toward. None when the first input
    is the source's own (reproduction stays exact) or the prompt was never rewritten."""
    from sqlalchemy import select
    from database import MediaItem
    from .tools.library import _parse_generation_metadata

    try:
        mid = int(media_id)
    except (TypeError, ValueError):
        return None
    item = (await session.execute(select(MediaItem).where(MediaItem.id == mid))).scalar_one_or_none()
    if not item:
        return None
    gen = _parse_generation_metadata(item) or {}
    meta = gen.get("prompt_metadata") if isinstance(gen.get("prompt_metadata"), dict) else {}
    written = meta.get("original_prompt")
    if not meta.get("auto_improve_enabled") or not isinstance(written, str) or not written.strip():
        return None
    if written.strip() == str(gen.get("prompt") or "").strip():
        return None
    new_first = _first_input(input_images)
    for entry in gen.get("source_inputs") or []:
        if not isinstance(entry, dict) or entry.get("role") not in (None, "source_image", "input_image", "start_image"):
            continue
        if new_first is not None and new_first in (entry.get("media_id"), entry.get("file_path")):
            return None
        break
    # An agent's own prompt is plain text here as it was there.
    return {"prompt": written, "enhance": True, "typed": meta.get("literal") is not True}


async def source_prompt_for_vary(session, media_id: Any) -> Optional[Dict[str, Any]]:
    """For params_from + vary on an image made with varied choices: the prompt as it
    was written and the detail level it was prepared at, so the rest really varies.
    None when the image wasn't varied (reproduction stays exact)."""
    from sqlalchemy import select
    from database import MediaItem
    from .tools.library import _parse_generation_metadata

    try:
        mid = int(media_id)
    except (TypeError, ValueError):
        return None
    item = (await session.execute(select(MediaItem).where(MediaItem.id == mid))).scalar_one_or_none()
    if not item:
        return None
    gen = _parse_generation_metadata(item) or {}
    record = gen.get("prompt_program")
    written = (gen.get("prompt_metadata") or {}).get("original_prompt") if isinstance(gen.get("prompt_metadata"), dict) else None
    if not isinstance(record, dict) or not isinstance(written, str) or not written.strip():
        return None
    level = record.get("level") or "off"
    return {"prompt": written, "enhance": {"expand": True, "off": False}.get(level, "fill")}
