"""Prompt enhancement routes for AI-assisted prompt editing."""
from core.logging import get_logger
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, Field
import asyncio
import json
import re

from core.dependencies import get_db_session

from prompts import get_prompt
from llm import llm_complete_text, EntitlementError
from llm_http import LLMProviderHTTPError
from llm_correlation import llm_correlation_context
from model_family import is_non_photo_model, model_family
from input_roles import CHANGE, InputRole, all_references, classify_input_roles, from_json

router = APIRouter(prefix="/api/prompt", tags=["prompt"])
log = get_logger(__name__)


def _provider_http_exception(e: LLMProviderHTTPError) -> HTTPException:
    """Preserve the assistant provider's rejection instead of reporting a 500."""
    message = f"The tool assistant rejected the request (HTTP {e.upstream_status})."
    if e.upstream_message:
        message += f" Provider message: {e.upstream_message}"
    return HTTPException(
        status_code=502,
        detail={
            "code": "llm_provider_error",
            "message": message,
            "upstream_status": e.upstream_status,
            "upstream_message": e.upstream_message,
            "upstream_metadata": e.upstream_metadata,
        },
    )


def _entitlement_http_exception(e: EntitlementError) -> HTTPException:
    """EntitlementError -> a typed 402 the frontend can classify on status +
    code, not by matching the message string (which is Stimma Cloud's raw
    upstream text and may change)."""
    return HTTPException(
        status_code=402,
        detail={"code": "subscription_required", "message": str(e)},
    )


# Map a modelFamily (from model_family.py) to a prompt-enhancement style. The
# style picks which system prompt /improve uses. Families not listed fall back
# to prose enhancement — that covers Flux/Klein, SD3.x (natural-language T5
# encoder), and anything unknown.
_KEYWORD_FAMILIES = frozenset({
    "sdxl", "sdxl-turbo", "sdxl-lightning", "sd-1.5", "sd-2",
})
_VIDEO_FAMILIES = frozenset({
    "stable-video-diffusion", "wan-2.2", "wan-2.1", "wan-other",
    "hunyuan-video", "minimax-h3", "ltx-video", "ltx-2.5", "mochi", "cogvideo",
    "veo-3", "veo-2", "kling", "runway-gen", "sora", "seedance",
})


def enhancement_mode(
    family: str, is_video: bool = False, is_image_edit: bool = False, is_audio: bool = False
) -> str:
    """Map (task, modelFamily) to an enhancement style.

    The TASK is authoritative for audio, video and edits: any audio tool gets the
    sound-focused ``audio`` style, video tools get cinematography (or their
    model-specific video style), and a
    natural-language image model fed input image(s) gets ``edit`` — all regardless
    of whether the model string is recognized (``is_audio`` / ``is_video`` /
    ``is_image_edit`` come from the tool's I/O, not the model name).
    ``_VIDEO_FAMILIES`` is only a fallback for callers that don't pass the task.
    The remaining styles are model-specific: ``ideogram`` (structured JSON) and
    ``keyword`` (booru tags for SD1.5/SDXL) keep their style even when editing
    (they describe the target, not an instruction over the input); everything else
    is ``edit`` when input images are present, else ``prose``.
    """
    if is_audio:
        return "audio"
    if family == "minimax-h3" and (is_video or family in _VIDEO_FAMILIES):
        return "minimax-h3"
    if family == "ltx-2.5":
        return "ltx-2.5"
    if is_video or family in _VIDEO_FAMILIES:
        return "cinematography"
    if family == "minimax-h3-image":
        return "minimax-h3-image-edit" if is_image_edit else "minimax-h3-image"
    if family == "qwen-image-2.1":
        return "qwen-image-2.1-edit" if is_image_edit else "qwen-image-2.1"
    if family == "flux-3-klein":
        return "flux3-klein-edit" if is_image_edit else "flux3-klein"
    if family == "krea-2" and not is_image_edit:
        return "krea-2"
    if family == "ideogram":
        return "ideogram"
    if family in _KEYWORD_FAMILIES:
        return "keyword"
    if is_image_edit:
        return "edit"
    return "prose"


# The improve requests' own wording, beside the guides (which are hashed whole):
# part of the per-image improver's cache key, so a change here writes prompts afresh.
# improve-7: LoRA triggers are told as intent: a token goes in as written, a phrase is worked in organically.
# improve-6: a video from a start frame follows the frame where the request describes its people or place differently.
# improve-5: an edit whose images are all references is written as the new picture (input_roles).
# improve-4: every guide says never to add sexualized dress, pose or expression for a child or a teenager.
# improve-3: a model that makes no photos is named in the request too.
# improve-2: a picture is said to be a photo unless something sets another look.
IMPROVE_VERSION = "improve-7"

# Enhancement style -> the prompts.yaml key for its system prompt. ``ideogram``
# is intentionally absent: that family routes to /to-ideogram-json instead, and
# if it ever reaches /improve it falls back to the prose prompt.
_IMPROVE_PROMPT_BY_MODE = {
    "keyword": "improve_keyword_system_prompt",
    "cinematography": "improve_cinematography_system_prompt",
    "ltx-2.5": "improve_ltx_25_system_prompt",
    "minimax-h3": "improve_minimax_h3_system_prompt",
    "minimax-h3-image": "improve_minimax_h3_image_system_prompt",
    "minimax-h3-image-edit": "improve_minimax_h3_image_edit_system_prompt",
    "qwen-image-2.1": "improve_qwen_image_21_system_prompt",
    "qwen-image-2.1-edit": "improve_qwen_image_21_edit_system_prompt",
    "flux3-klein": "improve_flux3_klein_system_prompt",
    "flux3-klein-edit": "improve_flux3_klein_edit_system_prompt",
    "edit": "improve_image_edit_system_prompt",
    "audio": "improve_audio_system_prompt",
    "prose": "improve_system_prompt",
    "krea-2": "improve_krea2_system_prompt",
}


# The length each guide aims for, by mode and level: (low, high, unit). "fill" is
# the Medium level, "expand" the High one; a request without a level (classic
# Improve) aims for High. FLUX lines read prose too but want it shorter, so they
# have their own row. Modes without a row (edits, audio, H3, Ideogram) say
# nothing about length.
_LENGTH_TARGETS: Dict[str, Dict[str, Tuple[int, int, str]]] = {
    "keyword": {"fill": (15, 25, "tags"), "expand": (30, 45, "tags")},
    "prose-flux": {"fill": (40, 60, "words"), "expand": (80, 120, "words")},
    "krea-2": {"fill": (50, 80, "words"), "expand": (120, 180, "words")},
    "flux3-klein": {"fill": (80, 120, "words"), "expand": (200, 300, "words")},
    "qwen-image-2.1": {"fill": (100, 150, "words"), "expand": (250, 350, "words")},
    "minimax-h3-image": {"fill": (50, 80, "words"), "expand": (100, 160, "words")},
    "prose": {"fill": (50, 80, "words"), "expand": (100, 160, "words")},
    "cinematography": {"fill": (50, 80, "words"), "expand": (80, 120, "words")},
    "ltx-2.5": {"fill": (2, 4, "sentences"), "expand": (4, 8, "sentences")},
}
_FLUX_PROSE_FAMILIES = frozenset({
    "flux-1-dev", "flux-1-schnell", "flux-1-pro", "flux-1.1-pro", "flux-krea",
    "flux-kontext", "flux-klein", "flux-2", "flux-other",
})


def length_target(mode: str, level: Optional[str] = None,
                  family: Optional[str] = None) -> Optional[Tuple[int, int, str]]:
    """(low, high, unit) the guide aims for, or None where the mode has no target
    (and at the "off" level, which makes no rewrite)."""
    if level == "off":
        return None
    key = "prose-flux" if mode == "prose" and family in _FLUX_PROSE_FAMILIES else mode
    return _LENGTH_TARGETS.get(key, {}).get(level or "expand")


# What each level adds, said before the ceiling so the levels differ by how much
# concrete detail they ask for, not only by the ceiling. Per unit: tag lists are
# counted in tags, prose in things named.
_LEVEL_DETAIL = {
    ("fill", "tags"): (
        "Detail: Medium. Convert the request, then add the five to eight concrete tags the picture most "
        "needs: for a person the request has, what they do and hold and a garment when none is given; "
        "and objects of the place."),
    ("expand", "tags"): (
        "Detail: High. Convert the request, then add ten to twenty concrete tags: for each person the "
        "request has, the pose, what they do and hold, garments when none are given and a framing tag when "
        "none is given; and the objects, surfaces and background of the place."),
    ("fill", "words"): (
        "Detail: Medium. Add the two or three concrete things the picture most needs."),
    ("expand", "words"): (
        "Detail: High. Give the picture its full set of concrete things: what each person the request has does "
        "and holds, what they wear when the request leaves it open, four to six objects of the place with their "
        "materials and where they sit, and the camera's position (\"seen from across the room\", \"a close-up\") when "
        "no framing is given. This is more than "
        "Medium adds, never padding: no mood, no light nobody named, no sentence without a new thing."),
}


def fitted_target(target: Optional[Tuple[int, int, str]], prompt: str) -> Optional[Tuple[int, int, str]]:
    """The target for this prompt on the per-image path. A prompt already at or past
    the low end keeps its length and gets the level's room on top, so a long prompt is
    improved like any other and never cut down to the ceiling."""
    if not target:
        return None
    low, high, unit = target
    length = prompt_length(prompt, unit)
    if length < low:
        return target
    return (low, max(high, length + (high - low)), unit)


def _length_target_guidance(target: Optional[Tuple[int, int, str]], *, late: bool = False,
                            level: Optional[str] = None, long_prompt: bool = False) -> str:
    """The guide's closing length line: the target's top end as a ceiling, never a
    quota, so nothing pushes the model to pad a prompt that needs little.
    late: the per-image improver, which may return a prompt as it is; its level
    (fill = Medium, expand = High) says first how much concrete detail to add.
    long_prompt: the prompt is already at length, so the line says to keep what it has."""
    if not target:
        return ""
    _low, high, unit = target
    amount = f"{high} {unit}" if unit == "sentences" else f"about {high} {unit}"
    text = (f"Length: at most {amount}. This is a ceiling, not a target: stop when nothing "
            "concrete is left to add, however short the prompt still is.")
    if late:
        if long_prompt:
            text += (" The prompt is already long: keep every thing it names, make it read as one clear "
                     "description, and add only the concrete things the picture still lacks.")
        else:
            text += " If the prompt already names what the picture needs, return it with only the changes this model's format needs."
        detail = _LEVEL_DETAIL.get((level or "expand", "tags" if unit == "tags" else "words"))
        if detail:
            text = f"{detail}\n{text}"
    return text


# Rough output tokens per unit, for the max_tokens clamp.
_TOKENS_PER_UNIT = {"words": 1.3, "tags": 4, "sentences": 35}
_SENTENCE_END_RE = re.compile(r"[.!?]+(?=\s|$)")


def prompt_length(prompt: str, unit: str) -> int:
    """The prompt's length in the target's unit, comment lines and value marks left out:
    words split on whitespace, tags on commas, sentences at their closing stop."""
    text = "\n".join(line for line in prompt.splitlines() if not line.lstrip().startswith("#"))
    text = text.replace("⟦", "").replace("⟧", "")
    if unit == "tags":
        return sum(1 for item in text.split(",") if item.strip())
    if unit == "sentences":
        return sum(1 for piece in _SENTENCE_END_RE.split(text) if piece.strip())
    return len(text.split())


def improve_needed(prompt: str, mode: str, level: Optional[str], family: Optional[str] = None) -> bool:
    """Whether the per-image improver should call the model. Every level but "off"
    runs, whatever the prompt's length; "off" runs only where the model needs its
    format (H3). Classic Improve (no level) always runs."""
    if level == "off":
        return mode == "minimax-h3"
    return True


def improve_max_tokens(target: Optional[Tuple[int, int, str]]) -> int:
    """About 2.5 times the target's top end in tokens, between 256 and 8192."""
    if not target:
        return 8192
    _low, high, unit = target
    return max(256, min(8192, round(2.5 * high * _TOKENS_PER_UNIT[unit])))


def _qwen_image_refs_phrase(n: int) -> str:
    """The inputs a Qwen-Image-2.1 edit can address, e.g. "2 input images, <image1> and <image2>".
    A single input is referred to naturally, so it gets no tag."""
    tags = [f"<image{i}>" for i in range(1, max(1, n) + 1)]
    if len(tags) == 1:
        return "one input image"
    listed = ", ".join(tags[:-1]) + f" and {tags[-1]}"
    return f"{len(tags)} input images, {listed}"


def canvas_shape(width: Optional[int], height: Optional[int]) -> Optional[str]:
    """"landscape", "portrait" or "square" (within 15%), or None without a canvas."""
    if not width or not height or width <= 0 or height <= 0:
        return None
    ratio = width / height
    return "landscape" if ratio > 1.15 else "portrait" if ratio < 1 / 1.15 else "square"


def _fill_key(key: str) -> str:
    """The "off" level's guide for a mode, where one exists (MiniMax H3's: its format is
    required), else the mode's own guide. Other modes make no call at "off" (improve_needed)."""
    fill = "fill_" + key.removeprefix("improve_")
    return fill if get_prompt("prompt_enhancement", fill) else key


def guide_template(mode: str, fill: bool = False) -> str:
    """The prompts.yaml text this mode's style guide is filled from (its image-led
    cinematography variants aside), with style_guide's fallbacks."""
    key = _IMPROVE_PROMPT_BY_MODE.get(mode, "improve_system_prompt")
    if fill:
        key = _fill_key(key)
    return (get_prompt("prompt_enhancement", key) or get_prompt("prompt_enhancement", "improve_system_prompt")
            or DEFAULT_IMPROVE_SYSTEM_PROMPT)


def _qwen_canvas_guidance(width: Optional[int], height: Optional[int], exact: bool = True) -> str:
    """Tell the Qwen-Image-2.1 rewriter the frame it is composing for. exact=False names
    only its shape (a Fluent program serves every size of that shape)."""
    shape = {"landscape": "wide (landscape)", "portrait": "vertical (portrait)", "square": "square"}.get(
        canvas_shape(width, height) or "")
    if not shape:
        return ""
    frame = f"already fixed at {width}x{height}, a {shape} frame" if exact else f"already fixed as a {shape} frame"
    return (
        f"The canvas is {frame}. Compose for that "
        "orientation and name it in the opening sentence, but never write the ratio or size "
        "into the description."
    )


_ORDINALS = ("first", "second", "third", "fourth", "fifth",
             "sixth", "seventh", "eighth", "ninth", "tenth")


def _ordinal_image(n: int) -> str:
    """FLUX.3 Klein names references by ordinal: "the first image", ..."""
    return f"the {_ORDINALS[n - 1]} image" if 1 <= n <= len(_ORDINALS) else f"image {n}"


def _flux3_image_refs_phrase(n: int) -> str:
    """The references a FLUX.3 Klein edit receives, named the way its upsampler names them."""
    if n <= 1:
        return "one reference image"
    names = [_ordinal_image(i) for i in range(1, n + 1)]
    return f"{n} reference images in order: " + ", ".join(names[:-1]) + f" and {names[-1]}"


def _flux3_canvas_guidance(width: Optional[int], height: Optional[int], exact: bool = True) -> str:
    """FLUX.3 Klein's upsampler takes the canvas as a "TARGET CANVAS: W:H" line
    and composes for it without ever naming it. exact=False names only its shape."""
    shape = {"landscape": "wide", "portrait": "tall", "square": "square"}.get(canvas_shape(width, height) or "")
    if not shape:
        return ""
    frame = f"a {shape} {width}x{height} frame" if exact else f"a {shape} frame"
    return (
        f"The canvas is {frame}: compose for it (a wide canvas spreads "
        "content sideways, a tall one stacks it) and never mention the ratio or the canvas."
    )


def _input_images_phrase(n: int) -> str:
    """Human-readable count of input images for the edit system prompt."""
    return "an input image" if n <= 1 else f"{n} input images"


# The modes that write an instruction over input images, and the text-to-image mode
# each writes in instead when every input is a reference for a new picture.
_EDIT_MODES = frozenset({"edit", "qwen-image-2.1-edit", "flux3-klein-edit", "minimax-h3-image-edit"})


def _reference_mode(edit_mode: str, family: Optional[str]) -> str:
    if edit_mode == "edit":
        return "krea-2" if family == "krea-2" else "prose"
    return edit_mode.removesuffix("-edit")


def _input_name(edit_mode: str, n: int, count: int) -> str:
    """An input image as this model's prompts name it."""
    if edit_mode == "qwen-image-2.1-edit":
        return f"<image{n}>" if count > 1 else "the image"
    if edit_mode == "minimax-h3-image-edit":
        return f"<Picture {n}>"
    if edit_mode == "flux3-klein-edit" or count > 1:
        return _ordinal_image(n)
    return "the image"


def _references_guidance(edit_mode: str, roles: Sequence[InputRole]) -> str:
    """The closing part of a text-to-image guide whose picture is drawn from
    reference images: what each gives, and to point at it, not describe it."""
    count = len(roles)
    names = [_input_name(edit_mode, r.image, count) for r in roles]
    lines = "\n".join(f"- {name} gives {r.gives or 'what the request takes from it'}."
                      for name, r in zip(names, roles))
    phrase = "a reference image" if count == 1 else f"{count} reference images"
    # The example names the first reference's thing in the request's own word ("the woman").
    thing = (roles[0].gives or "").split(":")[0].strip()
    thing = thing if thing.lower().startswith("the ") and len(thing.split()) <= 4 else "the person"
    return (
        f"\n\nReference images: the image model also receives {phrase} with this description, and they set "
        f"how the things they give look.\n{lines}\n"
        "Write the new picture the request describes: its scene, setting, action and framing are the "
        "request's, never the references'. Name each thing a reference gives by its reference, as in "
        f"\"{thing} from {names[0]}\", using the request's own word for it, and leave its looks to the reference: do not describe a referenced "
        "person's face, hair, build, skin or outfit, an object's design, or a style the reference sets, "
        "unless the request changes it. A reference's own background, setting and pose are not part of the "
        "picture unless the request asks for them. Write everything else as above."
    )


def _roles_line(edit_mode: str, roles: Optional[Sequence[InputRole]]) -> str:
    """For an edit that also draws on references: which input is being changed and
    what each reference gives. Empty when every input is being changed."""
    if not roles or all(r.role == CHANGE for r in roles):
        return ""
    count = len(roles)
    parts = [
        f"{_input_name(edit_mode, r.image, count)} is "
        + ("the picture being changed" if r.role == CHANGE
           else f"a reference that gives {r.gives or 'what the request takes from it'}")
        for r in roles
    ]
    return "\n\nWhat each input is for: " + "; ".join(parts) + "."


# The cinematography prompts carry an {audio_guidance} slot because the right
# instruction flips entirely on whether the tool generates its own soundtrack.
_AUDIO_GENERATED_GUIDANCE = (
    "If the user gives spoken lines or sound effects, carry them through verbatim — modern "
    "video models render dialogue and audio, so these are content to keep, not motion to mime; "
    'never reduce a line to "her lips move". Keep them even when the speaker or source is '
    "offscreen or not visible{frame_clause}: an unseen voice or an off-camera sound is audio the "
    "model should produce, not a detail to drop because it doesn't move."
)

_AUDIO_SUPPLIED_GUIDANCE = (
    "The user supplied the soundtrack: the model reproduces that track exactly and generates no "
    "sound of its own, so write the picture that belongs to it — mouth movement and jaw "
    "articulation while a voice is heard, breath between phrases, an impact landing on a hit, "
    "movement carried on the tempo. Keep any words the user wrote and attribute them to the "
    "speaker; they tell the model what the mouth is doing. Don't write sound effects, ambience, "
    "or dialogue as things to produce — nothing you write changes the audio, and invented sound "
    "design only pulls the picture away from the real track."
)


def _audio_guidance(*, audio_conditioned: bool, image_variant: bool) -> str:
    """Pick the soundtrack instruction for the cinematography prompts."""
    if audio_conditioned:
        return _AUDIO_SUPPLIED_GUIDANCE
    return _AUDIO_GENERATED_GUIDANCE.format(
        frame_clause=" in the frame" if image_variant else ""
    )


# Whatever a picture or a pinned clip shows is set already. A second description of it,
# even a slightly different one, is what makes H3 jump or cut to reconcile the two.
_H3_DONT_REDESCRIBE = (
    "Do not describe what the pictures show: the people and how they look, their clothes, the "
    "place, the light, the colors or the framing. Where the request describes any of these, leave "
    "that description out unless the request asks to change it; keep what it has them do and say."
)


def _h3_pins_guidance(seconds: float, reference_manifest: Optional[List[Dict[str, Any]]]) -> str:
    """The pinned pictures and clips on the target timeline, for any task."""
    pins = []
    for item in reference_manifest or []:
        if item.get("kind") != "keyframe" or item.get("picture") is False:
            continue
        at = float(item.get("at") or 0.0)
        length = float(item.get("length") or 0.0)
        if length > 0:
            what = f"a {length:.2f}-second clip" + (" with its sound" if item.get("sound") else "")
        else:
            what = "a still frame"
        where = "the end" if seconds and at >= seconds else f"{min(at, seconds or at):.2f} seconds"
        pins.append(f"- at {where}: {what}")
    if not pins:
        return ""
    return (
        "\nThe target video is also pinned to these moments on its timeline. They are not tags. "
        "Each pin sets everything it shows at its time: the people and how they look, their clothes, "
        "the place, the light, the framing and the camera position. You cannot see them; refer to "
        "them by their time and never describe what they show, because a second description that "
        "differs from the picture makes the model cut or jump to it. Where the request describes "
        "how the people, their clothes or the place look, leave that out too: the pin already shows "
        "it. Write only what changes from "
        "each pin: the action, and any camera or subject movement the request asks for. A clip "
        "pinned at the start is the opening of this same take: begin with what happens next and "
        "keep it one unbroken shot unless the request asks for a cut. Keep every cut the request "
        "asks for:\n" + "\n".join(pins)
    )


def h3_alignment_line(task: Optional[str], duration: Optional[float], final_shot: Optional[int] = None) -> str:
    """The fixed line an image-anchored H3 prompt opens with ("" for T2VA and REF2VA).
    `final_shot` fills the last shot's number; None leaves it as N, for guidance."""
    shot = "N" if final_shot is None else str(final_shot)
    end_time = f"{max(0.0, float(duration or 0.0)):.2f}"
    if task == "i2va":
        return ("For the target video, at 0.00 seconds into the target video, <Picture 1> "
                "(from [Shot 1]) is fully referenced.")
    if task == "fl2va":
        return ("How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns "
                f"with the 0.00-second mark of the target video; Picture 2 (from Shot {shot}) aligns with the "
                f"{end_time}-second mark of the target video.")
    if task == "l2va":
        return (f"How the reference pictures align with the target video — <Picture 1> (from [Shot {shot}]) "
                f"aligns with the {end_time}-second mark of the target video.")
    return ""


_H3_FIRST_FIELD = "integrated_multimodal_description:"


_H3_BLOCK_PARTS_RE = re.compile(r"<d>(.*?)</d>", re.IGNORECASE | re.DOTALL)
_H3_SPEAKER_RE = re.compile(r"^\(S\d+\)\s*")
_H3_LANGUAGE_RE = re.compile(r"^\[[^\[\]\n]+\]\s*")


def _h3_tidy_dialogue_block(match: "re.Match") -> str:
    """One <d> block as H3 reads it: a speaker ID the model put inside moves in front,
    and quote marks around the whole line go (the block already marks the words)."""
    inner = match.group(1).strip()
    speaker = language = ""
    for _ in range(2):  # either order: (S1) [English] or [English] (S1)
        if not speaker and (m := _H3_SPEAKER_RE.match(inner)):
            speaker, inner = m.group(0).strip(), inner[m.end():]
        if not language and (m := _H3_LANGUAGE_RE.match(inner)):
            language, inner = m.group(0).strip(), inner[m.end():]
    words = inner.strip()
    if (len(words) >= 2 and words[0] in "\"\u201c" and words[-1] in "\"\u201d"
            and not re.search(r'["\u201c\u201d]', words[1:-1])):
        words = words[1:-1].strip()
    block = "<d>" + (f"{language} " if language else "") + words + "</d>"
    return f"{speaker} {block}" if speaker else block


def h3_tidy_rewrite(prompt: str, task: Optional[str], duration: Optional[float]) -> str:
    """The rewrite from its first field on, behind the task's fixed opening line, with
    its dialogue blocks tidied. Whatever the model wrote before the first field (its own
    try at the line, a stray fence label, copied instructions) goes. Unchanged when the
    field is missing."""
    start = prompt.find(_H3_FIRST_FIELD)
    if start < 0:
        return prompt
    body = _H3_BLOCK_PARTS_RE.sub(_h3_tidy_dialogue_block, prompt[start:].strip())
    shots = [int(n) for n in re.findall(r"\[Shot\s+(\d+)\]", body)]
    line = h3_alignment_line(task, duration, max(shots, default=1))
    return f"{line}\n\n{body}" if line else body


def _h3_opening_line(line: str, fill: str = "", *, written_for_you: bool = False) -> str:
    """The required first line, last and set apart. Instructions written right
    under it read as more of the line, and the model copied them into prompts.
    written_for_you: the improver adds the line itself after the rewrite, so the
    writer begins at integrated_multimodal_description: (models left it out or
    mangled it, and the prompt went to H3 unimproved)."""
    if written_for_you:
        return (
            "\n\nBegin your prompt directly with integrated_multimodal_description:. The line that aligns "
            "the pictures with the video is added in front of it for you; do not write it."
        )
    return (
        "\n\nThe prompt you write MUST begin with the opening line below, then one blank line, then "
        "integrated_multimodal_description:. Copy only that one line; nothing in these instructions "
        "goes into the prompt." + (f" {fill}" if fill else "") + "\n\n" + line
    )


def _h3_task_guidance(
    task: Optional[str],
    duration: Optional[float],
    reference_manifest: Optional[List[Dict[str, Any]]] = None,
    *,
    line_written_for_you: bool = False,
) -> str:
    """Exact MiniMax H3 Context-IR alignment rules for the active task.
    line_written_for_you: the improver adds the opening line itself (_h3_opening_line)."""
    seconds = max(0.0, float(duration or 0.0))

    def opening(fill: str = "") -> str:
        return _h3_opening_line(h3_alignment_line(task, duration), fill, written_for_you=line_written_for_you)

    pins = _h3_pins_guidance(seconds, reference_manifest)
    if task == "ref2va":
        entries = []
        for item in reference_manifest or []:
            label = str(item.get("label") or "").strip()
            kind = str(item.get("kind") or "reference")
            if not label:
                continue
            if kind == "video_audio":
                meaning = "the soundtrack extracted from the same-numbered reference video"
            elif kind == "video":
                meaning = "reference video frames"
            elif kind == "image":
                meaning = "reference image"
            else:
                meaning = "standalone reference audio"
            entries.append(f"- <{label}>: {meaning}")
        mapping = "\n".join(entries) or "- No references were supplied."
        guidance = (
            "This is REF2VA. "
            + ("Do not write first-frame or last-frame alignment headers. " if pins else
               "Do not write first-frame, last-frame, or timeline-alignment instructions. ")
            + "Begin directly with integrated_multimodal_description. The model receives references in "
            "the exact presentation order below; these tags are positional and must not be renamed, "
            "renumbered, swapped, or described as keyframes:\n"
            f"{mapping}\n"
            "Use every listed tag at least once in integrated_multimodal_description. Say what each "
            "reference controls (identity, appearance, style, motion, camera behavior or voice) by "
            "naming its tag, as in \"the woman from <Picture 1>\", and leave what it looks like to the "
            "reference: do not describe a referenced person's face, hair, build or clothes, or a "
            "referenced place, unless the request changes it. "
            "A paired <Audio N> appears immediately before its matching <Video N> in the model input, "
            "but they remain distinct tags and should be assigned distinct audio/video roles."
        )
        if pins:
            guidance += pins + "\nReference images set identity and appearance here, not the framing."
        return guidance
    if task == "i2va":
        return (
            "This is I2VA. Picture 1 already sets the style, the subjects, the place, the colors and the "
            "composition. Start Shot 1 from it by referring to what it shows, as in \"the woman in "
            "Picture 1\", then describe what changes from it: action onset, continuous development, and "
            "the result or reaction, and how the camera behaves. " + _H3_DONT_REDESCRIBE + pins
            + opening()
        )
    if task == "fl2va":
        return (
            "This is FL2VA. Prefer one continuous shot unless the user explicitly requests cuts. Describe "
            "the observable path from Picture 1 through intermediate changes until pose, objects, "
            "composition, camera, and lighting land on Picture 2 at the end; do not merely describe two "
            "static images. " + _H3_DONT_REDESCRIBE + pins
            + opening("Replace N with the actual final shot number (normally 1).")
        )
    if task == "l2va":
        return (
            "This is L2VA. Infer a plausible preceding state and describe a continuous path that "
            "converges on Picture 1's exact final composition. " + _H3_DONT_REDESCRIBE + pins
            + opening("Replace N with the actual final shot number.")
        )
    return (
        "This is T2VA. Do not add an image-alignment instruction; begin directly with "
        "integrated_multimodal_description. Build the complete audiovisual timeline from the user's text."
        + pins
    )


def _h3_audio_guidance(generate_audio: bool) -> str:
    if generate_audio:
        return (
            "Audio generation is enabled. Preserve requested dialogue verbatim and describe requested "
            "ambience, physical sounds, and score in their proper sections. Do not invent dialogue or music."
        )
    return (
        "Audio generation is disabled. Keep the three required fields, but write overall_soundscape: N/A "
        "and non_diegetic_music: N/A. Describe visible speaking or sound-causing actions only as visible "
        "motion; do not invent audio content."
    )


_H3_DIALOGUE_BLOCK_RE = re.compile(r"<d>.*?</d>", re.IGNORECASE | re.DOTALL)
_H3_DIALOGUE_INTENT_RE = re.compile(
    r"\b(?:dialogue|voiceover|narration|narrator|speaks?|says?|asks?|replies?|"
    r"shouts?|whispers?|yells?|sings?|chants?)\b",
    re.IGNORECASE,
)
_H3_NEGATED_DIALOGUE_RE = re.compile(
    r"\b(?:(?:no|without)\s+(?:spoken\s+)?(?:dialogue|speech|voiceover|narration|singing)|"
    r"(?:does\s+not|doesn't|never)\s+(?:speak|say|sing|narrate))\b",
    re.IGNORECASE,
)
_H3_VISIBLE_TEXT_ATTRIBUTION_RE = re.compile(
    r"\b(?:sign|banner|label|screen|poster|caption|subtitle|text)\s+"
    r"(?:reads?|says?|shows?|displays?)\b",
    re.IGNORECASE,
)
_H3_SCRIPT_LINE_RE = re.compile(r"(?m)^\s*[A-Z][A-Z0-9 _-]{0,30}:\s*\S+")


def _h3_input_has_dialogue(prompt: str) -> bool:
    """Whether the user actually supplied or requested spoken words."""
    if _H3_DIALOGUE_BLOCK_RE.search(prompt):
        return True
    without_negations = _H3_NEGATED_DIALOGUE_RE.sub("", prompt)
    without_visible_text = _H3_VISIBLE_TEXT_ATTRIBUTION_RE.sub("", without_negations)
    return bool(
        _H3_DIALOGUE_INTENT_RE.search(without_visible_text)
        or _H3_SCRIPT_LINE_RE.search(without_visible_text)
    )


def _h3_input_has_spoken_words(prompt: str) -> bool:
    """Whether the input supplies actual words to speak: quoted lines, <d> blocks or
    script lines. "She speaks to the camera" asks for talking but supplies none."""
    return bool(_DIALOGUE_QUOTE_RE.search(prompt) or _H3_DIALOGUE_BLOCK_RE.search(prompt)
                or _H3_SCRIPT_LINE_RE.search(prompt))


def _h3_supplied_lines(prompt: str) -> List[str]:
    """The words the input gives to speak, in order: quoted lines, <d> blocks, script lines."""
    lines: List[Tuple[int, str]] = []
    for m in _DIALOGUE_QUOTE_RE.finditer(prompt):
        lines.append((m.start(), m.group(0)[1:-1].strip()))
    for m in _H3_BLOCK_PARTS_RE.finditer(prompt):
        lines.append((m.start(), _H3_LANGUAGE_RE.sub("", _H3_SPEAKER_RE.sub("", m.group(1).strip())).strip()))
    for m in _H3_SCRIPT_LINE_RE.finditer(prompt):
        lines.append((m.start(), m.group(0).split(":", 1)[1].strip()))
    seen, out = set(), []
    for _, line in sorted(lines):
        line = line.strip("\"\u201c\u201d ")
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _h3_pinned_sound(reference_manifest: Optional[List[Dict[str, Any]]]) -> List[Tuple[float, float]]:
    """(start, end) seconds of every span whose sound is pinned without a picture."""
    spans = []
    for item in reference_manifest or []:
        if item.get("kind") == "keyframe" and item.get("picture") is False:
            at = float(item.get("at") or 0.0)
            spans.append((at, at + float(item.get("length") or 0.0)))
    return spans


def _h3_dialogue_guidance(
    prompt: str,
    reference_manifest: Optional[List[Dict[str, Any]]] = None,
    *,
    list_lines: bool = False,
) -> str:
    """list_lines: name the request's own lines, so the writer has each one to copy."""
    spans = _h3_pinned_sound(reference_manifest)
    if spans:
        times = ", ".join(
            f"from {start:.2f} to {end:.2f} seconds" if end > start else f"from {start:.2f} seconds on"
            for start, end in spans
        )
        pinned = (
            f"PINNED SOUND: The sound {times} is guided by a supplied recording, with its timing. "
            "Keep the role the request and context give it: dialogue, narration, music, ambience or "
            "effects. Only where it is someone speaking on screen, describe who speaks and their "
            "delivery and expression. Leave any words to the recording: no <d> blocks, quoted lines "
            "or speaker IDs for that time, since a written line would compete with the recorded one."
        )
        if not _h3_input_has_dialogue(prompt):
            return pinned + " Add no other spoken, sung or narrated words."
        return (
            pinned + " Other words the user supplied keep these rules: use only spoken, sung, "
            "narrated, or voiceover words explicitly supplied by the user, word for word, inside "
            "<d>[Language] ...</d>, and never compose a line."
        )
    if _h3_input_has_dialogue(prompt) and not _h3_input_has_spoken_words(prompt):
        return (
            "NO WORDS GIVEN: The user asks for talking, singing or narration but supplies no words. "
            "Show it as visible performance only: who talks, to whom, their expression, gestures and "
            "mouth movement. Write no <d> blocks, speaker IDs or quoted words, and never compose a line."
        )
    if not _h3_input_has_dialogue(prompt):
        return (
            "NO DIALOGUE: The user's input contains no requested spoken, sung, narrated, or "
            "voiceover words. Do not introduce speaker IDs, speech attribution, <d> blocks, "
            "singing, narration, or voiceover. Do not turn visible text into speech. Characters "
            "produce no intelligible words unless the user explicitly supplied them. If the user "
            "requested visible talking without supplying words, describe only the visible nonverbal "
            "performance and do not compose a line."
        )
    return (
        "PRESERVING DIALOGUE: Use only spoken, sung, narrated, or voiceover words explicitly "
        "supplied by the user. Never compose, complete, paraphrase, or infer a line. Preserve the "
        "original language and every word and punctuation mark. Give each speaker a stable ID such "
        "as (S1), reused across shots. Put delivery outside the dialogue block and the exact supplied "
        "words inside <d>[Language] ...</d>. For voiceover, use the exact phrase \"says in an "
        "off-screen voiceover\" and immediately state that the corresponding on-screen character's "
        "lips remain completely closed. Use <scenetrans> for a supplied line continuing across a cut "
        "and <cutoff> when supplied speech is truncated by the video ending."
        + _h3_lines_to_copy(prompt if list_lines else "")
    )


def _h3_lines_to_copy(prompt: str) -> str:
    lines = _h3_supplied_lines(prompt)
    if not lines:
        return ""
    return (
        "\nThe lines to speak, each copied word for word into its own dialogue block, once, at the "
        "moment it is said, as in: The woman in Picture 1 (S1) smiles and says <d>[English] See you "
        "tomorrow.</d>\n" + "\n".join(f"- {line}" for line in lines)
    )

# Raster formats we can hand to a VLM. Source frames in other formats (or video)
# are simply not shown — enhancement falls back to the text-only path.
_VLM_IMAGE_FORMATS = frozenset({"jpg", "jpeg", "png", "webp", "bmp", "gif", "tiff"})

# The frontend swaps real [bracketed] spans for __VERBATIM_A__ placeholders before
# enhancement and restores them after, so a legitimate token always echoes one in
# the input prompt.
_VERBATIM_TOKEN_RE = re.compile(r"__VERBATIM_[A-Z]__")

# A double-quoted span (straight or curly) signals dialogue the user wants spoken.
# Single quotes are excluded — contractions ("don't", "she's") would false-positive.
_DIALOGUE_QUOTE_RE = re.compile(r'["“][^"“”]+["”]')


def _protected_text_guidance(
    prompt: str, *, keyword_mode: bool = False, cinematography: bool = False,
    audio_conditioned: bool = False, marked: bool = False,
    translate: bool = False, literal: bool = False,
) -> str:
    """Build the 'PRESERVING PROTECTED TEXT' block for the spans actually present.

    The improve_* system prompts carry a ``{protected_text_guidance}`` slot that
    this fills per request. We only tell the model about the kinds of protected
    span this prompt actually contains — guidance about placeholders/brackets/
    wildcards the user never used is pure distraction, and a fast model can latch
    onto it (e.g. inventing a bare ``__VERBATIM_A__`` token that then reaches the
    image model). Returns "" for a plain prose prompt so it gets no such chatter.
    ``keyword_mode`` adds the comma-separated-tag nuance the SD1.5/SDXL prompt needs.
    ``cinematography`` adds a dialogue bullet when the prompt quotes spoken lines —
    the video prompt's motion-only framing otherwise drops the words and keeps only
    the lip movement. ``audio_conditioned`` keeps that bullet but drops the claim
    that the model voices the line: with a supplied track it doesn't, and the words
    are there to align the visible performance. ``marked``: the prompt carries
    ⟦marked⟧ values, the user's choices, to be copied exactly (or translated
    naturally when ``translate`` is True). ``literal``: an agent's prompt, whose braces
    and # lines are ordinary text; its [tags] may be the model's own, so they stay.
    """
    bullets: List[str] = []
    if marked:
        if translate:
            bullet = (
                "- Text inside ⟦ ⟧ marks: each is the user's choice. Preserve its exact meaning translated "
                "naturally into the target language (unless it is a proper noun, made-up LoRA trigger token like ohwx, or input "
                "reference like <image1>/<Picture 1>), and omit the ⟦ ⟧ marks from the final prompt. "
                "Never drop, split up, or contradict a marked choice elsewhere."
            )
            from prompt_programs.vocab import vocabulary
            bullet += "".join(" " + x for k in vocabulary().ordered_kinds() for x in k.improve)
            if keyword_mode:
                bullet += (" Keep each translated marked choice as one concise tag; never break "
                           "it into smaller tags or retag its parts. Add your tags around it.")
        else:
            bullet = (
                "- Text inside ⟦ ⟧ marks: each is the user's choice. Copy the words inside the marks character for "
                "character, with their capitals and lower case as given, and keep the marks around them. Change "
                "the sentence around a value, never the value: one that starts in lower case goes inside a "
                "sentence (\"A cat sleeps beside ⟦a red vase⟧\"), not at its start with a capital added. "
                "Never restate a value in other words, split it up or contradict it elsewhere."
            )
            # What each kind of marked value is (vocab/kinds/*.json improve): a camera value is how the
            # picture is taken, a light value is the light itself.
            from prompt_programs.vocab import vocabulary
            bullet += "".join(" " + x for k in vocabulary().ordered_kinds() for x in k.improve)
            if keyword_mode:
                bullet += (" Each marked value is one tag, kept whole however long it is, with its marks: never break "
                           "it into smaller tags or retag its parts. Add your tags around it.")
        bullets.append(bullet)
    if cinematography and _DIALOGUE_QUOTE_RE.search(prompt):
        if audio_conditioned:
            bullets.append(
                '- Quoted dialogue (e.g. she says, "..."): keep the spoken words exactly as '
                "written and attribute them to the speaker — they mark what is being said in "
                "the supplied audio, so the visible performance lines up with it."
            )
        else:
            bullets.append(
                '- Quoted dialogue (e.g. she says, "..."): keep the spoken words exactly as '
                "written and present them as a spoken line — they are content the video model "
                'voices, never motion to mime (don\'t reduce them to "her lips move").'
            )
    if _VERBATIM_TOKEN_RE.search(prompt):
        bullets.append(
            "- Placeholder tokens of the form __VERBATIM_A__, __VERBATIM_B__ … "
            "(always __VERBATIM_ + one capital letter + __). Copy each through exactly, "
            "as an opaque object — never translate it, renumber it, rephrase around it, "
            'or turn it into the word "verbatim".'
        )
    if re.search(r"\[[^\[\]]+\]", prompt):
        bullets.append("- [Bracketed text]: keep the brackets and their contents exactly as written.")
    if not literal and re.search(r"\{[^{}]+\}", prompt):
        bullets.append("- {a|b|c} and {{name}} wildcards: keep the braces and structure intact.")
    if any(line.lstrip().startswith("#") for line in prompt.splitlines()):
        # The guides read a # line as a note; in a literal prompt it is a heading or a hashtag.
        bullets.append(
            "- Lines starting with '#' are part of this request (a heading, for example), not notes: "
            "keep what they say in your output." if literal else
            "- Lines starting with '#' are notes to you — follow them, but never include them in your output."
        )

    if not bullets:
        return ""

    lead = "Carry each one into your output unchanged"
    lead += ", each as its own comma-separated tag:" if keyword_mode else ":"
    return "PRESERVING PROTECTED TEXT\nThe prompt contains protected spans. " + lead + "\n" + "\n".join(bullets)


# The image guides make a picture a photo unless something sets another look;
# a model made only for anime-style pictures is such a thing.
_NON_PHOTO_MODES = frozenset({"prose", "krea-2", "keyword", "qwen-image-2.1", "flux3-klein"})


def _non_photo_model_guidance(model: Optional[str], mode: str) -> str:
    if mode not in _NON_PHOTO_MODES or not is_non_photo_model(model):
        return ""
    return ("\n\nThis image model draws anime-style illustrations, not photos: never call the picture a photo "
            "or add photo words the request does not give.")


def _medium_line(model: Optional[str], *, tags: bool) -> str:
    """The improve request's reminder of the photo default, or of a model that makes no photos."""
    if is_non_photo_model(model):
        return "This image model draws anime-style illustrations, so never call it a photo."
    if tags:
        return 'End with "photo" unless something in it implies another look or it is of a made thing (a logo, a poster).'
    return "Say that it is a photo unless something in it implies another look or it is of a made thing (a logo, a poster)."


def element_guidance_text(context: Optional[Dict[str, Any]], surface: str) -> str:
    from elements.resolver import element_guidance_text as _text
    return _text(context, surface)


def _lora_guidance(lora_context: List[Dict[str, Any]], *, keyword_mode: bool = False) -> str:
    """The trigger words and notes of the LoRAs that are on for this image, told as
    their intent: a made-up token goes in as it is, a phrase sets the scene in the
    prompt's own words. keyword_mode: a tag list, where each trigger is its own tag."""
    useful = [lo for lo in lora_context or [] if (lo.get("trigger_words") or (lo.get("notes") or "").strip())]
    if not useful:
        return ""  # nothing the prompt needs: LoRAs work by being on
    lines = []
    for lora in useful:
        words = ", ".join(f'"{w}"' for w in lora.get("trigger_words") or []) or "none"
        notes = (lora.get("notes") or "").strip() or "none"
        lines.append(f"- {lora.get('name')}: trigger words {words}; notes: {notes}")
    using = (
        " Each trigger goes in as written, a tag of its own near the start." if keyword_mode else
        " Use them as someone writing this prompt by hand would. A made-up token, like \"ohwx woman\", goes "
        "in exactly as written, where it reads naturally. A trigger in ordinary words, like \"2000s smartphone "
        "candid photo of\", says what the LoRA is for: let it set the scene and work it into the prompt "
        "organically, in your own words and language, rather than pasting it on."
    )
    return (
        "\n\nLoRAs (add-on model weights) are switched on for this image. They work by being on: their "
        "names are not prompt text, so never write a LoRA's name. Their trigger words are how the user calls "
        "them up in a prompt." + using + " A LoRA without trigger words needs nothing in the prompt. The "
        "notes are the user's own guidance for prompting that LoRA: follow them. Don't explain any of this in "
        "your output.\n"
        + "\n".join(lines)
    )


def _strip_hallucinated_placeholders(output: str, source: str) -> str:
    """Drop __VERBATIM_X__ tokens the model invented (absent from the input).

    A token present only in the output is a hallucination — left in, it reaches the
    image model as literal garbage (and can fail the job with 'Invalid params').
    Remove each one and tidy the whitespace it leaves behind. Tokens that echo the
    input are real placeholders and pass through untouched.
    """
    allowed = set(_VERBATIM_TOKEN_RE.findall(source))
    hallucinated = sorted({t for t in _VERBATIM_TOKEN_RE.findall(output) if t not in allowed})
    if not hallucinated:
        return output

    log.warning(f"improve: stripped hallucinated placeholder(s) {hallucinated} from model output")
    cleaned = output
    for tok in hallucinated:
        # [ \t]* (not \s*) so we don't merge across newlines into comment/other lines.
        cleaned = re.sub(r"[ \t]*" + re.escape(tok) + r"[ \t]*", " ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([,.;:!?])", r"\1", cleaned)
    return cleaned.strip()


async def _load_source_image_b64(
    session: AsyncSession, media_id: int, max_size: int = 1024,
    prepared_path: Optional[str] = None,
    crop_shape: Optional[tuple[float, float]] = None,
) -> Optional[str]:
    """Load a library image by id and return EXIF-corrected base64 JPEG, or None.

    `prepared_path`, when given, is the input as the tool receives it (cropped,
    flipped, scaled...) and is shown instead of the library original.

    Used to show an i2v source frame to the enhancement model. Best-effort: any
    failure (missing item, unreadable file, non-raster format) returns None so
    the caller falls back to text-only enhancement.
    """
    loaded = await _load_source_image(session, media_id, max_size, prepared_path, crop_shape)
    return loaded[0] if loaded else None


async def _load_source_image(
    session: AsyncSession, media_id: Optional[int], max_size: int = 1024,
    prepared_path: Optional[str] = None,
    crop_shape: Optional[tuple[float, float]] = None,
) -> Optional[Tuple[str, Tuple[int, int]]]:
    """_load_source_image_b64, plus the image's (width, height) before it was shrunk
    for the enhancer: the shape the tool receives."""
    try:
        import io
        import base64
        from pathlib import Path
        from database import MediaItem
        from utils.image_ops import open_oriented

        if prepared_path:
            path = Path(prepared_path)
            if path.suffix.lower().lstrip(".") not in _VLM_IMAGE_FORMATS:
                return None
        else:
            item = await session.get(MediaItem, media_id)
            if not item or not item.file_path:
                return None
            if (item.file_format or "").lower() not in _VLM_IMAGE_FORMATS:
                return None
            path = Path(item.file_path)
        if not path.exists():
            return None

        img = open_oriented(path)
        try:
            if crop_shape:
                from start_frame_crops import center_crop
                img = center_crop(img, crop_shape)
            size = (int(img.size[0]), int(img.size[1]))
            if img.mode != "RGB":
                img = img.convert("RGB")
            if max(img.size) > max_size:
                img.thumbnail((max_size, max_size))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=90)
            return base64.b64encode(buffer.getvalue()).decode("utf-8"), size
        finally:
            img.close()
    except Exception as e:
        log.warning(f"improve: could not load source image {media_id or prepared_path}: {e}")
        return None


class ImprovePromptRequest(BaseModel):
    prompt: str
    instructions: Optional[str] = None
    # The tool's model string (api id / checkpoint name). Classified server-side
    # via model_family() to pick the enhancement style; the raw string never
    # egresses. Absent -> prose enhancement.
    model: Optional[str] = None
    # Whether the tool outputs video. Authoritative for cinematography routing —
    # the task is known, so we don't depend on the model string being recognized.
    is_video: bool = False
    # Whether the tool outputs audio (text-to-audio / music / sound / speech).
    # Authoritative for the sound-focused audio style — like is_video, the task is
    # known, so routing doesn't depend on recognizing the model string.
    is_audio: bool = False
    # Number of input images the tool will edit (image-to-image / inpaint / edit).
    # >0 on a natural-language image model routes to the edit style, which frames
    # the prompt as an instruction over the input image(s) rather than a fresh
    # scene to describe. 0 for text-to-image. Ignored for video/keyword/ideogram.
    input_image_count: int = 0
    # What each input image is for, decided once per submit from the prompt as typed
    # (input_roles.roles_for_submit), as [{image, role, gives}]. None: the improver
    # asks about this prompt itself.
    input_roles: Optional[List[Dict[str, Any]]] = None
    # Whether the tool is generating against a supplied audio track (LTX
    # image+audio-to-video, lip-sync, avatar). On the cinematography path this
    # flips the soundtrack instruction: the model reproduces the track rather than
    # scoring the clip, so invented sound design and dialogue are wrong.
    audio_conditioned: bool = False
    # For image-to-video: the library id of the source/first frame. When present
    # on the cinematography path, the frame is shown to the model so the prompt
    # animates the real image. Ignored for other styles.
    media_id: Optional[int] = None
    # MiniMax H3's local base model consumes a task-specific Context-IR shape.
    # These are derived from the live generation parameters by the submit route.
    h3_task: Optional[str] = None
    h3_duration: Optional[float] = None
    h3_media_ids: List[Optional[int]] = Field(default_factory=list)
    h3_reference_manifest: List[Dict[str, Any]] = Field(default_factory=list)
    h3_generate_audio: bool = True
    # Library ids of the tool's input images in presentation order (None for
    # an input that isn't a library item). Qwen-Image-2.1 edits address inputs
    # positionally as <image1>, <image2>, ..., so its enhancer is shown them.
    input_media_ids: List[Optional[int]] = Field(default_factory=list)
    # Positional with input_media_ids: the prepared file (cropped, flipped,
    # scaled...) the tool receives for a slot, None where the input is used
    # as-is. The enhancer is shown the prepared file in place of the original.
    input_image_paths: List[Optional[str]] = Field(default_factory=list)
    start_frame_crop_shape: Optional[tuple[float, float]] = None
    # Target canvas, when known. Qwen-Image-2.1's rewriter composes the frame
    # for its orientation rather than guessing one.
    width: Optional[int] = None
    height: Optional[int] = None
    # Project whose model override should apply, when the editor is scoped
    # to one. Absent -> the profile's Tool Assistant setting.
    project_id: Optional[int] = None
    # Trigger words and notes for the LoRAs this generation uses:
    # [{name, trigger_words, notes}]. See lora_notes.py.
    lora_context: List[Dict[str, Any]] = Field(default_factory=list)
    # The elements attached on the tool: {guidance, elements: [{name, instructions: {enhance, ...}}]}.
    # See elements/resolver.py.
    element_context: Optional[Dict[str, Any]] = None
    # The detail level of the per-image improver: "off" (Yours), "fill" (Medium)
    # or "expand" (High). Absent for classic Improve, which aims for High but
    # never accepts the prompt back unchanged.
    level: Optional[Literal["off", "fill", "expand"]] = None
    # Whether the prompt carries ⟦marked⟧ values to be copied exactly.
    marked: bool = False
    # An agent's prompt: nothing in it is prompt box syntax (prompt_pipeline's `literal`).
    literal: bool = False
    # Tab's Fluent session scope key: when set, runs as a throwaway fork off the
    # tab's `fluent` scoped chat instead of a cold standalone completion.
    scope_key: Optional[str] = Field(default=None, max_length=256)
    # Optional target language (English name, e.g. "Japanese") for a combined
    # improve + translate pass in one throwaway fork.
    target_language: Optional[str] = None
    # Drawn Fluent/Direct fixed values (post-verbatim extraction) that must be
    # returned individually verifiable in JSON during combined improve + translate.
    drawn_values: List[str] = Field(default_factory=list)
    # Optional Fluent session ID bound before retries so a retry never reopens an ended session.
    session_id: Optional[str] = Field(default=None, max_length=128)


class ImprovePromptResponse(BaseModel):
    improved_prompt: str


# Language code → English name for the Translate control. Mirrors the
# frontend's promptLanguages.ts (code/english pairs); used by in-process
# callers (post-processing chain executor) that hold the stored code.
PROMPT_LANGUAGE_ENGLISH_BY_CODE = {
    "zh-Hans": "Simplified Chinese",
    "zh-Hant": "Traditional Chinese",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ja": "Japanese",
    "ko": "Korean",
}


class TranslatePromptRequest(BaseModel):
    prompt: str
    # The target language as a human-readable English name, e.g. "Simplified
    # Chinese" — the frontend maps its language code to this before sending.
    target_language: str
    # Project whose model override should apply, when the editor is scoped
    # to one. Absent -> the profile's Tool Assistant setting.
    project_id: Optional[int] = None
    # Tab's Fluent session scope key (runs as a throwaway fork off the Fluent chat).
    scope_key: Optional[str] = Field(default=None, max_length=256)
    # Optional Fluent session ID bound before retries so a retry never reopens an ended session.
    session_id: Optional[str] = Field(default=None, max_length=128)


class TranslatePromptResponse(BaseModel):
    translated_prompt: str


class IdeogramJsonRequest(BaseModel):
    prompt: str
    # Target canvas, so the model can compose layout / bounding boxes for the
    # real aspect ratio rather than guessing. Optional — falls back to 1:1.
    width: Optional[int] = None
    height: Optional[int] = None
    # Project whose model override should apply, when the editor is scoped
    # to one. Absent -> the profile's Tool Assistant setting.
    project_id: Optional[int] = None
    # Tab's Fluent session scope key (runs as a throwaway fork off the Fluent chat).
    scope_key: Optional[str] = Field(default=None, max_length=256)
    # Optional target language (English name) for combined translate + Ideogram JSON.
    target_language: Optional[str] = None
    # Optional Fluent session ID bound before retries so a retry never reopens an ended session.
    session_id: Optional[str] = Field(default=None, max_length=128)
    # Reference images the tool receives. More than zero makes this an edit, which
    # Ideogram 4.6 reads as an instruction caption instead of a caption of the whole
    # image. Library ids and prepared files are positional, as on ImprovePromptRequest:
    # slot N is "image N" to the model.
    input_image_count: int = 0
    input_media_ids: List[Optional[int]] = Field(default_factory=list)
    input_image_paths: List[Optional[str]] = Field(default_factory=list)
    # An edit is drawn on image 1's shape, whatever width and height say, unless the
    # tool is set to edit at that resolution.
    edit_at_resolution: bool = False
    references_only: bool = False
    element_context: Optional[Dict[str, Any]] = None


class IdeogramJsonResponse(BaseModel):
    json_prompt: str


# Default system prompts (used if not configured in config.yaml)
DEFAULT_IMPROVE_SYSTEM_PROMPT = """You are a helpful assistant that improves image generation prompts.
Your job is to take a prompt and make it better while preserving the user's original intent.

Guidelines:
- Turn sparse requests into complete, concrete visual descriptions
- Describe the subject's appearance, pose, clothing, setting, and lighting when unspecified
- Fix grammar and spelling issues
- Add clarity where the intent is unclear
- Enhance descriptive language where appropriate
- Keep the same subject, style, and mood
- For an already detailed prompt, refine its wording while retaining all specific choices
- Output ONLY the improved prompt, no explanations or additional text"""

async def style_guide(request: "ImprovePromptRequest", session,
                      fill: bool = False, exact_canvas: bool = True,
                      roles: Optional[Sequence["InputRole"]] = None) -> Tuple[str, List[Tuple[int, str]], str]:
    """How to write a prompt for this request's image model: the per-model system prompt
    with this request's slots filled (images, canvas, audio, protected text, LoRAs), the
    source images the writer should see, and the mode. The enhancer rewrites one prompt
    with it.
    fill: the "off" level's guide where the mode has one (fill_*: MiniMax H3's format),
    keeping the user's words, instead of the full improver (improve_*).
    exact_canvas=False: the canvas by its shape alone, not its size.
    roles: what each input image is for (input_roles). When every input is a
    reference, the request describes a new picture: the mode's text-to-image guide
    writes it, told what each reference gives, instead of the edit guide."""
    # Pick the enhancement style. Task drives video (cinematography) and edits
    # (input images on a natural-language model); model family drives the rest
    # (keyword / ideogram / prose). Falls back to prose for unknown families and
    # missing model strings.
    family = model_family(request.model)
    mode = enhancement_mode(
        family,
        is_video=request.is_video,
        is_image_edit=request.input_image_count > 0,
        is_audio=request.is_audio,
    )

    # i2v: on the cinematography paths, show the source frame to the model so the
    # prompt animates the real image. Best-effort — if the frame can't be loaded
    # we fall back to the text-only cinematography prompt.
    # Each input is shown as the tool receives it: a cropped (or otherwise
    # prepared) input shows its prepared file, not the library original.
    prepared = request.input_image_paths
    edit_mode = mode
    references = mode in _EDIT_MODES and all_references(roles)
    if references:
        mode = _reference_mode(mode, family)

    async def load_slot(slot: int, media_id: Optional[int]) -> Optional[str]:
        path = prepared[slot] if slot < len(prepared) else None
        if slot == 0 and request.start_frame_crop_shape:
            return await _load_source_image_b64(session, media_id, crop_shape=request.start_frame_crop_shape)
        if path:
            return await _load_source_image_b64(session, media_id, prepared_path=path)
        return await _load_source_image_b64(session, media_id)

    source_images_b64: List[tuple[int, str]] = []
    if references:
        # The writer describes the new picture from the request, told what each
        # reference gives; shown the images, it would re-describe them.
        pass
    elif mode == "minimax-h3":
        for slot, media_id in enumerate(request.h3_media_ids):
            if media_id is None:
                continue
            loaded = await load_slot(slot, media_id)
            if loaded:
                source_images_b64.append((slot + 1, loaded))
    elif mode in ("qwen-image-2.1-edit", "flux3-klein-edit", "minimax-h3-image-edit"):
        for slot, media_id in enumerate(request.input_media_ids):
            if media_id is None:
                continue
            loaded = await load_slot(slot, media_id)
            if loaded:
                source_images_b64.append((slot + 1, loaded))
    elif mode in {"cinematography", "ltx-2.5"} and request.media_id is not None:
        loaded = await load_slot(0, request.media_id)
        if loaded:
            source_images_b64.append((1, loaded))

    prompt_key = _IMPROVE_PROMPT_BY_MODE.get(mode, "improve_system_prompt")
    if source_images_b64 and mode == "cinematography":
        prompt_key = "improve_cinematography_image_system_prompt"
    elif source_images_b64 and mode == "ltx-2.5":
        prompt_key = "improve_ltx_25_image_system_prompt"
    if fill:
        prompt_key = _fill_key(prompt_key)
    prompt_from_file = get_prompt("prompt_enhancement", prompt_key)
    if not prompt_from_file and prompt_key != "improve_system_prompt":
        # A family-specific prompt isn't configured — fall back to prose.
        prompt_from_file = get_prompt("prompt_enhancement", "improve_system_prompt")
    system_prompt = prompt_from_file if prompt_from_file else DEFAULT_IMPROVE_SYSTEM_PROMPT
    # Fill the input-image count (edit prompt only — no-op elsewhere), then the
    # protected-text slot with guidance ONLY for spans this prompt actually
    # contains; collapse the blank lines the slot leaves behind when it's empty.
    system_prompt = system_prompt.replace(
        "{input_images_desc}", _input_images_phrase(request.input_image_count)
    )
    system_prompt = system_prompt.replace(
        "{qwen_image_refs}", _qwen_image_refs_phrase(request.input_image_count)
    )
    system_prompt = system_prompt.replace(
        "{canvas_guidance}", _qwen_canvas_guidance(request.width, request.height, exact_canvas)
    )
    system_prompt = system_prompt.replace(
        "{flux3_image_refs}", _flux3_image_refs_phrase(request.input_image_count)
    )
    system_prompt = system_prompt.replace(
        "{flux3_canvas_guidance}", _flux3_canvas_guidance(request.width, request.height, exact_canvas)
    )
    system_prompt = system_prompt.replace(
        "{audio_guidance}",
        _audio_guidance(
            audio_conditioned=request.audio_conditioned,
            image_variant=bool(source_images_b64),
        ),
    )
    system_prompt = system_prompt.replace(
        "{h3_task_guidance}", _h3_task_guidance(
            request.h3_task, request.h3_duration, request.h3_reference_manifest,
            line_written_for_you=True,
        )
    )
    system_prompt = system_prompt.replace(
        "{h3_audio_guidance}", _h3_audio_guidance(request.h3_generate_audio)
    )
    system_prompt = system_prompt.replace(
        "{h3_dialogue_guidance}", _h3_dialogue_guidance(
            request.prompt, request.h3_reference_manifest, list_lines=True)
    )
    system_prompt = system_prompt.replace(
        "{protected_text_guidance}",
        _protected_text_guidance(
            request.prompt,
            keyword_mode=(mode == "keyword"),
            marked=request.marked and not (request.target_language and request.drawn_values),
            literal=request.literal,
            # H3's dialogue guidance says where its lines go (<d> blocks).
            cinematography=(mode in {"cinematography", "ltx-2.5"}),
            audio_conditioned=request.audio_conditioned,
            translate=bool(request.target_language and request.target_language.strip()),
        ),
    )
    target = length_target(mode, request.level, family)
    fitted = fitted_target(target, request.prompt)
    system_prompt = system_prompt.replace(
        "{length_target}", _length_target_guidance(
            fitted if request.level else target, late=request.level is not None,
            level=request.level, long_prompt=bool(request.level) and fitted != target)
    )
    # Per-request parts close the guide, so the text before them stays the same
    # across requests and can be cached; empty slots leave only blank lines.
    system_prompt = (system_prompt.rstrip()
                     + (_references_guidance(edit_mode, roles or []) if references else "")
                     + _non_photo_model_guidance(request.model, mode)
                     + _lora_guidance(request.lora_context, keyword_mode=(mode == "keyword"))
                     + element_guidance_text(request.element_context, "enhance"))
    system_prompt = re.sub(r"\n{3,}", "\n\n", system_prompt)
    return system_prompt, source_images_b64, mode


def _adapt_style_guide_for_target_language(
    system_prompt: str,
    target_language: str,
    *,
    drawn_json: bool = False,
) -> str:
    """Adapt model style guides for a target language and (when ``drawn_json`` is True)
    the single JSON response contract so guide instructions govern the ``"prompt"`` field
    without contradicting the target language or JSON format."""
    lang = target_language.strip()
    prompt_field = 'the JSON "prompt" field as ' if drawn_json else ""
    text = system_prompt
    # Override hardcoded English-only prose directives across model guides
    text = re.sub(
        r"(?i)\bOutput one flowing paragraph in English\b",
        f"Write {prompt_field}one flowing paragraph in {lang}",
        text,
    )
    text = re.sub(
        r"(?i)\bWrite the core fields in English\.",
        f"Write the core fields in {lang}.",
        text,
    )
    text = re.sub(
        r"(?i)\bWrite the fields in English\.",
        f"Write the fields in {lang}.",
        text,
    )
    text = re.sub(
        r"(?i)\bas a finished-image description in English\.",
        f"as a finished-image description in {lang}.",
        text,
    )
    text = re.sub(
        r"(?i)\bas one English paragraph:",
        f"as {prompt_field}one paragraph in {lang}:",
        text,
    )
    text = re.sub(
        r"(?i)\bTurn the request into one long English paragraph\b",
        f"Turn the request into {prompt_field}one long paragraph in {lang}",
        text,
    )
    text = re.sub(
        r"(?i)\b(1-[34])\s+English\s+sentences\b",
        rf"\1 {lang} sentences",
        text,
    )
    text = re.sub(
        r"(?i)\bWrite the description in English whatever language the request arrives in;",
        f"Write the description in {lang};",
        text,
    )
    text = re.sub(
        r"(?i)\bLanguage:\s*write the instruction in Chinese if the user wrote in Chinese, otherwise in English\.",
        f"Language: write the instruction in {lang}.",
        text,
    )
    text = re.sub(
        r"(?i)\bAll prose is English,\s*ALWAYS\s*[—-]\s*even when the user's request is written in another language;",
        f"Write all prose in {lang};",
        text,
    )
    text = re.sub(
        r"(?i)\bAll prose is English;",
        f"Write all prose in {lang};",
        text,
    )
    # Override verbatim/marked-copy instructions across prose, Krea 2, and keyword/SDXL guides when translating
    text = re.sub(
        r'(?i)keeping any made-up trigger token and ⟦marked⟧ value exactly:[^\n.]*\.',
        f"keeping any made-up trigger token unchanged and translating any ⟦marked⟧ value naturally into {lang} without ⟦ ⟧ marks.",
        text,
    )
    text = re.sub(
        r'(?i)a marked one is copied as it is,\s*"⟦sunrise⟧",\s*never "morning light"',
        f"a marked one keeps its exact meaning translated into {lang} without ⟦ ⟧ marks",
        text,
    )
    text = re.sub(
        r"(?i)\bwith\s+its\s+marks\b",
        f"translated into {lang} without ⟦ ⟧ marks",
        text,
    )
    if drawn_json:
        text = re.sub(
            r"(?im)^([ \t]*-\s*)Output one line of comma-separated tags,",
            r'\1Write the JSON "prompt" field as one line of comma-separated tags,',
            text,
        )
        text = re.sub(
            r"(?im)^[ \t]*(?:-\s*)?(?:output|return)\s+only\b[^\n]*$",
            "",
            text,
        )
        text = re.sub(
            r"(?i)\b(?:output|return)\s+only\s+the\s+(?:caption|prompt|description|editing instruction|tag list|final model prompt|motion prompt|rewritten prompt|final caption|final H3 prompt|instruction)[^.\n]*\.?",
            "",
            text,
        )
        text = re.sub(
            r"(?i)\boutput\s+the\s+(?:caption|instruction)\s+and\s+nothing\s+else\.?",
            'write the text for the JSON "prompt" field.',
            text,
        )
        text = re.sub(r"(?i),?\s*\bno\s+JSON\b,?", "", text)
        text = re.sub(r"(?i)\bJSON\s+or\s+", "", text)
        text = re.sub(r"(?i),\s*JSON\b", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _target_language_guidance(
    target_language: Optional[str],
    *,
    json_mode: bool = False,
    drawn_values: Optional[List[str]] = None,
    instruction_caption: bool = False,
) -> str:
    """Closing language instruction for combined improve+translate or translate+Ideogram-JSON forks."""
    lang = (target_language or "").strip()
    if not lang:
        return ""
    if json_mode and instruction_caption:
        return (
            f"\n\nTarget language: write high_level_instruction and every desc in {lang}. "
            "Keep all JSON key names and every type value exactly as specified, in English. "
            "Keep quoted text that appears in the image, and any __VERBATIM_X__ placeholders, unchanged "
            "and untranslated, inside double quotation marks."
        )
    if json_mode:
        return (
            f"\n\nTarget language: write every natural-language description field in {lang} "
            "(high_level_description, style_description values, background, and element desc). "
            "Keep all JSON key names in English snake_case as specified, keep color_palette hex codes unchanged, "
            "and keep rendered verbatim copy in 'text' fields and any __VERBATIM_X__ placeholders unchanged. "
            'When a __VERBATIM_X__ placeholder represents rendered lettering or sign text, place that exact '
            '__VERBATIM_X__ placeholder directly inside the corresponding {"type": "text"} element\'s "text" field '
            "without translating it."
        )
    if drawn_values:
        items = "\n".join(f'- "{i}": {val}' for i, val in enumerate(drawn_values, 1))
        return (
            f"\n\nTarget language & response format: all style, content, and formatting rules above apply "
            f'specifically to the string value of the JSON "prompt" field. Write that "prompt" field in {lang} '
            "as a natural, fluent speaker would write it. "
            "Preserve every visual detail and every ⟦marked⟧ drawn value's exact meaning (translated naturally into "
            f"{lang} unless it is a proper noun, made-up LoRA trigger token like ohwx, or input reference like <image1>/<Picture 1>). "
            "Keep all <imageN>/<Picture N> input references, __VERBATIM_X__ placeholders, made-up LoRA trigger tokens, and "
            "model-required syntax verbatim. "
            'Return ONLY one JSON object (no markdown fences, no commentary): '
            '{"prompt": "<final rewritten prompt in target language without ⟦ ⟧ marks>", '
            '"values": {"1": "<exact translated phrase for drawn value 1 as it appears verbatim in prompt>", ...}}. '
            "Include every numbered drawn value below under its exact number key in \"values\" and use that exact "
            f"phrase verbatim inside \"prompt\":\n{items}"
        )
    return (
        f"\n\nTarget language: write the final rewritten prompt in {lang} as a natural, fluent speaker would write it. "
        "Preserve every visual detail and every ⟦marked⟧ value's exact meaning (translated naturally into the target "
        "language unless it is a proper noun, made-up LoRA trigger token like ohwx, or input reference like <image1>/<Picture 1>). "
        "Keep all <imageN>/<Picture N> input references, __VERBATIM_X__ placeholders, made-up LoRA trigger tokens, and "
        "model-required syntax verbatim. "
        "Output ONLY the final prompt in the target language."
    )


_OUTER_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*[ \t]*\n(.*?)\n[ \t]*```\s*$", re.S)
_LABELED_FENCE_RE = re.compile(r"```(?:text|txt|prompt|markdown|md|json|JSON)?[ \t]*\n(.*?)\n[ \t]*```", re.S)


def _unwrap_fenced_text(text: str) -> str:
    """Unwrap a markdown fenced code block returned by a coding agent while keeping bare replies intact."""
    cleaned = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip()
    if not cleaned:
        return ""
    m = _OUTER_FENCE_RE.match(cleaned)
    if m:
        return m.group(1).strip()
    blocks = list(_LABELED_FENCE_RE.finditer(cleaned))
    if len(blocks) == 1:
        # Unwrap when the model added brief framing prose around a single fenced answer.
        inner = blocks[0].group(1).strip()
        if inner:
            return inner
    return cleaned


def _format_agent_task(
    lead: str,
    prompt_text: str,
    *,
    instructions: Optional[str] = None,
    roles_line: str = "",
    output_format: str,
    prompt_lang: str = "text",
) -> str:
    """Format a standalone per-image prompt task in first/second-person coding-agent style."""
    sections = [
        lead,
        f"## My Draft Prompt\n```{prompt_lang}\n{prompt_text}\n```",
    ]
    if instructions and instructions.strip():
        sections.append(f"## My Additional Instructions\n{instructions.strip()}")
    if roles_line and roles_line.strip():
        sections.append(f"## Input Image Roles\n{roles_line.strip()}")
    sections.append(f"## Output Format\n{output_format}")
    return "\n\n".join(sections)


async def _complete_enhancement_text(
    messages: List[Dict[str, Any]],
    *,
    llm_config: Any,
    max_tokens: int,
    temperature: float,
) -> str:
    """Run a standalone per-image enhancement completion (orthogonal to Fluent sessions)."""
    return await llm_complete_text(
        config=llm_config,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
    )


def _trace_user_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("text"):
                    parts.append(str(item["text"]))
                elif item.get("type") == "image_url":
                    parts.append("[image]")
        return "\n".join(parts)
    return str(content or "")


def _finish_improver_trace_exc(
    trace_entry: Optional[Dict[str, Any]],
    trace_started: float,
    exc: BaseException,
) -> None:
    if trace_entry is None or trace_entry.get("status") != "running":
        return
    import prompt_improver_trace as improver_trace
    from agent_runtime.small_calls import PlanCallError
    from llm_resolver import LLMUnavailableError

    if isinstance(exc, asyncio.CancelledError):
        improver_trace.finish_call(
            trace_entry, trace_started, status="canceled", error="Cancelled", error_code="canceled"
        )
    elif isinstance(exc, asyncio.TimeoutError):
        improver_trace.finish_call(
            trace_entry, trace_started, status="timeout", error="Request timed out", error_code="timeout"
        )
    elif isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            msg = str(detail.get("message") or detail)
            code = str(detail.get("code") or f"http_{exc.status_code}")
        else:
            msg = str(detail or f"HTTP {exc.status_code}")
            code = f"http_{exc.status_code}"
        improver_trace.finish_call(
            trace_entry, trace_started, status="error", error=msg, error_code=code
        )
    elif isinstance(exc, LLMUnavailableError):
        improver_trace.finish_call(
            trace_entry, trace_started, status="error", error=str(exc), error_code=exc.code
        )
    elif isinstance(exc, PlanCallError):
        improver_trace.finish_call(
            trace_entry, trace_started, status="error", error=exc.error.message, error_code=exc.error.error_type
        )
    elif isinstance(exc, LLMProviderHTTPError):
        msg = f"HTTP {exc.upstream_status}: {exc.upstream_message}" if exc.upstream_message else f"HTTP {exc.upstream_status}"
        improver_trace.finish_call(
            trace_entry, trace_started, status="error", error=msg, error_code="llm_provider_error"
        )
    elif isinstance(exc, EntitlementError):
        improver_trace.finish_call(
            trace_entry, trace_started, status="error", error=str(exc), error_code="subscription_required"
        )
    else:
        improver_trace.finish_call(
            trace_entry, trace_started, status="error", error=str(exc) or type(exc).__name__, error_code=type(exc).__name__
        )


@router.post("/improve", response_model=ImprovePromptResponse)
async def improve_prompt(request: ImprovePromptRequest, session: AsyncSession = Depends(get_db_session)):
    """
    Auto-improve an image generation prompt using AI in a standalone per-image thread.

    Fleshes out sparse requests and refines detailed descriptions while
    preserving the original intent. Classic Improve retries unchanged model
    responses; the per-image improver (``level`` set) accepts them, and makes no
    call only at the "off" level (``improve_needed``).
    """
    if not request.prompt.strip():
        # Nothing to improve (e.g. a tool with no prompt input) — don't spend
        # an LLM call asking the model to improve an empty string.
        return ImprovePromptResponse(improved_prompt=request.prompt)
    family = model_family(request.model)
    request_mode = enhancement_mode(
        family, is_video=request.is_video, is_image_edit=request.input_image_count > 0, is_audio=request.is_audio)
    if not improve_needed(request.prompt, request_mode, request.level, family):
        return ImprovePromptResponse(improved_prompt=request.prompt)

    from agent_runtime.small_calls import PlanCallError
    from llm_resolver import LLMUnavailableError, get_effective_llm_config

    try:
        llm_config = await get_effective_llm_config('tool_assistant', request.project_id)
    except LLMUnavailableError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": str(e)},
        )

    # "off" reaches the model only where it needs its format, and keeps the user's words.
    # Edits: what each input image is for. A submit asks once about the prompt as
    # typed and hands the answer down (input_roles); the Improve button's prompt is
    # the typed one, so it asks here on a standalone call. A request that describes a
    # new picture of what the images show is written as that picture, not as an edit.
    roles: Optional[List[InputRole]] = None
    if request_mode in _EDIT_MODES and request.input_image_count > 0:
        roles = from_json(request.input_roles)
        if roles is None or len(roles) != request.input_image_count:
            from core.profile_context import get_current_profile
            with llm_correlation_context("prompt-agent"):
                roles = await classify_input_roles(
                    prompt=request.prompt, instructions=request.instructions,
                    count=request.input_image_count, llm_config=llm_config,
                    scope_key=None, profile_id=get_current_profile(),
                    project_id=request.project_id, session_id=None)
    system_prompt, source_images_b64, mode = await style_guide(
        request, session, fill=request.level == "off", roles=roles)
    translated_drawn_json = bool(request.target_language and request.target_language.strip() and request.drawn_values)
    if request.target_language and request.target_language.strip():
        system_prompt = _adapt_style_guide_for_target_language(
            system_prompt,
            request.target_language,
            drawn_json=translated_drawn_json,
        )
        system_prompt = system_prompt.rstrip() + _target_language_guidance(
            request.target_language,
            json_mode=False,
            drawn_values=request.drawn_values or None,
        )
    references = request_mode in _EDIT_MODES and mode not in _EDIT_MODES
    # Said in the request to a text-to-image guide that is drawing from references.
    t2i = "reference-guided" if references else "text-to-image"
    refs_note = " The image model will also receive the reference images listed in your instructions." if references else ""
    roles_line = "" if references else _roles_line(request_mode, roles)
    max_tokens = (improve_max_tokens(fitted_target(length_target(mode, request.level, family), request.prompt))
                  if request.level else 8192)
    log.info(
        f"Prompt improve mode={mode} images={len(source_images_b64)} "
        f"audio_conditioned={request.audio_conditioned}"
    )

    json_output_format = (
        'Please return a single fenced `json` block containing `{"prompt": "...", "values": {"1": "...", ...}}` '
        "with no commentary outside the block."
    )

    def _output_format(default_desc: str) -> str:
        if translated_drawn_json:
            return json_output_format
        return f"Please return only {default_desc} inside a fenced `text` block, with no commentary outside the block."

    # Build the user message in first/second-person coding-agent style
    if mode == "minimax-h3":
        lead = (
            f"Please help me adapt my draft prompt into MiniMax H3 {str(request.h3_task or 't2va').upper()} "
            f"Context-IR for a {float(request.h3_duration or 0):.2f}-second target video, following all rules in your instructions."
        )
        out_fmt = _output_format("the final model prompt")
    elif mode in ("minimax-h3-image", "minimax-h3-image-edit"):
        task = "reference-image edit" if mode.endswith("-edit") else "text-to-image"
        lead = (
            f"Please help me adapt my MiniMax H3 Image {task if not references else 'reference-guided'} draft prompt "
            f"following all rules in your instructions.{refs_note}"
        )
        out_fmt = _output_format("the finished-image caption")
    elif mode == "qwen-image-2.1-edit":
        lead = (
            f"Please help me adapt my Qwen-Image-2.1 edit prompt. The model receives "
            f"{_qwen_image_refs_phrase(request.input_image_count)}"
            + (" (attached below, labeled)" if source_images_b64 else "")
            + "."
        )
        out_fmt = _output_format("the final model prompt")
    elif mode == "qwen-image-2.1":
        lead = f"Please help me adapt my draft prompt as a Qwen-Image-2.1 {t2i} prompt.{refs_note}"
        out_fmt = _output_format("the final model prompt")
    elif mode == "flux3-klein-edit":
        lead = (
            f"Please help me adapt my FLUX.3 Klein edit prompt. The model receives "
            f"{_flux3_image_refs_phrase(request.input_image_count)}"
            + (" (attached below, labeled)" if source_images_b64 else "")
            + "."
        )
        out_fmt = _output_format("the final model prompt")
    elif mode == "flux3-klein":
        lead = f"Please help me adapt my draft prompt as a FLUX.3 Klein {t2i} caption.{refs_note}"
        out_fmt = _output_format("the final model prompt")
    elif mode == "ltx-2.5":
        frame_context = (
            " The attached image is the exact first frame; please ground the opening composition in it."
            if source_images_b64 else ""
        )
        lead = f"Please help me adapt my draft prompt as an LTX-2.5 audiovisual caption.{frame_context}"
        out_fmt = _output_format("the final model prompt")
    elif source_images_b64:
        # i2v: the attached frame is reference; my text is direction for
        # the clip, to be turned into motion/camera — not a prompt to "improve".
        lead = (
            "The attached image is the first frame. Please help me turn my direction for this clip "
            "into shot direction (motion and camera) following the rules in your instructions."
        )
        out_fmt = _output_format("the shot direction prompt")
    elif mode == "edit":
        # My text is an instruction applied to the input image(s) the model
        # already sees — refine it as an edit instruction, not a scene description.
        lead = "Please help me refine my image-edit instruction following all rules in your instructions."
        out_fmt = _output_format("the refined image-edit instruction")
    elif mode in ("prose", "krea-2"):
        lead = (
            "Please help me adapt my image prompt into a concrete visual description following the rules in your instructions. "
            "Add only concrete details the picture is missing and keep my original intent. Keep my people exactly as they are: "
            "add no one, and never write that someone is absent. Write about light only if my prompt names where it comes from. "
            + _medium_line(request.model, tags=False)
            + refs_note
        )
        out_fmt = _output_format("the rewritten prompt")
    elif mode == "keyword":
        marked_clause = (
            "and translate every marked value naturally into the target language"
            if translated_drawn_json
            else "and every marked value"
        )
        lead = (
            f"Please help me adapt my image prompt into a tag list for a tag-based image model. Keep every detail I stated "
            f"{marked_clause}, and add the concrete tags the picture is missing. Keep my people exactly as they are and "
            "add no one. " + _medium_line(request.model, tags=True)
        )
        out_fmt = _output_format("the tag list")
    elif request.instructions and request.instructions.strip():
        lead = "Please help me improve my draft prompt according to my instructions below."
        out_fmt = _output_format("the improved prompt")
    else:
        lead = "Please help me improve my draft prompt with a light touch while preserving my intent."
        out_fmt = _output_format("the improved prompt")

    user_content = _format_agent_task(
        lead,
        request.prompt,
        instructions=request.instructions,
        roles_line=roles_line,
        output_format=out_fmt,
    )

    if source_images_b64:
        # Multimodal: H3 may carry first and last frames; generic I2V carries one.
        image_parts = []
        for picture_number, image_b64 in source_images_b64:
            if mode == "minimax-h3":
                role = (
                    "reference image"
                    if request.h3_task == "ref2va"
                    else ("first frame" if picture_number == 1 else "last frame")
                )
                image_parts.append({"type": "text", "text": f"Picture {picture_number} ({role}):"})
            elif mode == "minimax-h3-image-edit":
                image_parts.append({"type": "text", "text": f"<Picture {picture_number}>:"})
            elif mode == "qwen-image-2.1-edit":
                image_parts.append({"type": "text", "text": f"<image{picture_number}>:"})
            elif mode == "flux3-klein-edit":
                image_parts.append({"type": "text", "text": f"{_ordinal_image(picture_number).capitalize()}:"})
            image_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}}
            )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": [
                {"type": "text", "text": user_content},
                *image_parts,
            ]},
        ]
    else:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]

    import prompt_improver_trace as improver_trace

    target_lang_clean = (request.target_language or "").strip() or None
    trace_op = "improve_translate" if target_lang_clean else "improve"
    level_part = request.level or "classic"
    trace_label = (
        f"Improve & translate ({level_part} · {mode} → {target_lang_clean})"
        if target_lang_clean
        else f"Improve ({level_part} · {mode})"
    )

    with llm_correlation_context("prompt-agent"):
        trace_entry: Optional[Dict[str, Any]] = None
        trace_started = 0.0
        try:
            log.info("Sending standalone prompt improve request")
            original_messages = messages

            for attempt in range(3):
                trace_entry, trace_started = improver_trace.start_call(
                    scope_key=request.scope_key,
                    op=trace_op,
                    label=trace_label,
                    mode=mode,
                    level=request.level,
                    target_language=target_lang_clean,
                    target_model=family or request.model,
                    attempt=attempt + 1,
                    llm_config=llm_config,
                    system_prompt=system_prompt,
                    input_prompt=request.prompt,
                    request_text=_trace_user_text(messages[-1]["content"]),
                    image_count=len(source_images_b64),
                )
                raw_improved = await _complete_enhancement_text(
                    messages,
                    llm_config=llm_config,
                    max_tokens=max_tokens,
                    temperature=0.7,
                )
                improved_prompt = _unwrap_fenced_text(raw_improved)
                if mode == "minimax-h3":
                    improved_prompt = h3_tidy_rewrite(
                        improved_prompt, request.h3_task, request.h3_duration)

                # Strip placeholder tokens the input never supplied.
                improved_prompt = _strip_hallucinated_placeholders(improved_prompt, request.prompt)
                if not improved_prompt.strip():
                    improver_trace.finish_call(
                        trace_entry,
                        trace_started,
                        status="error",
                        raw_response_text=raw_improved,
                        error="The tool assistant returned an empty prompt.",
                        error_code="prompt_enhancement_failed",
                    )
                    raise HTTPException(status_code=502, detail={
                        "code": "prompt_enhancement_failed",
                        "message": "The tool assistant returned an empty prompt. Generation was not started. "
                                   "Retry or check the Tool Screen model in Settings.",
                    })
                # A prompt that needs nothing comes back unchanged on purpose.
                if request.level or " ".join(improved_prompt.split()) != " ".join(request.prompt.split()):
                    improver_trace.finish_call(
                        trace_entry,
                        trace_started,
                        status="completed",
                        response_text=improved_prompt,
                        raw_response_text=raw_improved,
                    )
                    break
                log.warning("Prompt improve returned unchanged text", attempt=attempt + 1)
                improver_trace.finish_call(
                    trace_entry,
                    trace_started,
                    status="error",
                    response_text=improved_prompt,
                    raw_response_text=raw_improved,
                    error="Returned original prompt unchanged; retrying" if attempt < 2 else "Returned original prompt unchanged after 3 attempts.",
                    error_code="prompt_unchanged" if attempt < 2 else "prompt_enhancement_failed",
                )
                if attempt == 2:
                    raise HTTPException(status_code=502, detail={
                        "code": "prompt_enhancement_failed",
                        "message": "The tool assistant returned the original prompt unchanged after 3 attempts. "
                                   "Generation was not started. Retry or check the Tool Screen model in Settings.",
                    })
                # Start afresh instead of putting the failed copy into history,
                # which can encourage another identical answer. Keep the
                # original instructions and attached images on every attempt.
                feedback = (
                    "## Feedback on Previous Attempt\n"
                    "Your previous answer repeated my input unchanged. Please rewrite it using different wording. "
                    "For a sparse prompt, add concrete visual or sensory details appropriate to the medium. "
                    "For a detailed prompt, rephrase its sentences while keeping every specific subject, color, "
                    "material, number, action, and spatial relationship intact. Preserve protected text and required "
                    f"model formatting.\n\n{out_fmt}"
                )
                original_user = original_messages[-1]["content"]
                retry_user = (
                    f"{original_user}\n\n{feedback}" if isinstance(original_user, str)
                    else [*original_user, {"type": "text", "text": feedback}]
                )
                messages = [*original_messages[:-1], {"role": "user", "content": retry_user}]

            log.info(f"Prompt improve successful ({len(improved_prompt)} chars)")

            return ImprovePromptResponse(improved_prompt=improved_prompt)

        except asyncio.CancelledError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise
        except HTTPException as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise
        except asyncio.TimeoutError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            log.error("Prompt improve request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMUnavailableError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise HTTPException(
                status_code=e.status_code,
                detail={"code": e.code, "message": str(e)},
            )
        except PlanCallError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise HTTPException(
                status_code=502,
                detail={"code": e.error.error_type, "message": e.error.message},
            )
        except LLMProviderHTTPError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise _entitlement_http_exception(e)
        except Exception as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            log.error(
                "Prompt improve error",
                error_type=type(e).__name__,
            )
            raise HTTPException(status_code=500, detail=str(e))


@router.post("/translate", response_model=TranslatePromptResponse)
async def translate_prompt(request: TranslatePromptRequest):
    """
    Translate an image generation prompt into a target language using AI in a standalone per-image thread.

    Preserves verbatim [brackets], placeholder tokens, wildcard syntax, and
    comments — only the natural-language description is translated. This runs as
    a non-destructive generate-time step (after auto-improve), so the editor text
    is untouched.
    """
    from agent_runtime.small_calls import PlanCallError
    from llm_resolver import LLMUnavailableError, get_effective_llm_config

    target_lang = request.target_language.strip()
    if not target_lang:
        raise HTTPException(status_code=400, detail="target_language is required")

    if not request.prompt.strip():
        # Nothing to translate (e.g. a tool with no prompt input).
        return TranslatePromptResponse(translated_prompt=request.prompt)

    try:
        llm_config = await get_effective_llm_config('tool_assistant', request.project_id)
    except LLMUnavailableError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": str(e)},
        )

    system_prompt_template = get_prompt("prompt_enhancement", "translate_system_prompt")
    if not system_prompt_template:
        raise HTTPException(status_code=500, detail="translate_system_prompt not configured")
    system_prompt = system_prompt_template.replace("{target_language}", target_lang)

    user_content = _format_agent_task(
        f"Please help me translate my image prompt into **{target_lang}**, following all translation, verbatim, "
        "and placeholder preservation rules in your instructions.",
        request.prompt,
        output_format="Please return only the translated prompt inside a fenced `text` block, with no commentary outside the block.",
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    import prompt_improver_trace as improver_trace

    with llm_correlation_context("prompt-agent"):
        trace_entry, trace_started = improver_trace.start_call(
            scope_key=request.scope_key,
            op="translate",
            label=f"Translate → {target_lang}",
            mode="translate",
            target_language=target_lang,
            llm_config=llm_config,
            system_prompt=system_prompt,
            input_prompt=request.prompt,
            request_text=user_content,
        )
        try:
            log.info(f"Translating prompt (standalone) -> {target_lang}")

            raw_translated = await _complete_enhancement_text(
                messages,
                llm_config=llm_config,
                max_tokens=8192,
                temperature=0.3,
            )
            translated_prompt = _unwrap_fenced_text(raw_translated).strip()
            improver_trace.finish_call(
                trace_entry,
                trace_started,
                status="completed",
                response_text=translated_prompt,
                raw_response_text=raw_translated,
            )

            log.info(f"Prompt translate successful ({len(translated_prompt)} chars)")

            return TranslatePromptResponse(translated_prompt=translated_prompt)

        except asyncio.CancelledError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise
        except HTTPException as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise
        except asyncio.TimeoutError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            log.error("Prompt translate request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMUnavailableError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise HTTPException(
                status_code=e.status_code,
                detail={"code": e.code, "message": str(e)},
            )
        except PlanCallError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise HTTPException(
                status_code=502,
                detail={"code": e.error.error_type, "message": e.error.message},
            )
        except LLMProviderHTTPError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise _entitlement_http_exception(e)
        except Exception as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            log.error(
                "Prompt translate error",
                error_type=type(e).__name__,
            )
            raise HTTPException(status_code=500, detail=str(e))


def _extract_json_object(text: str) -> str:
    """Pull a single JSON object out of an LLM response and re-serialize it.

    Tolerates a ```json fence and leading/trailing prose, then validates by
    parsing, so callers get well-formed JSON or a clear error. The reply's
    outermost JSON value must be an object: [{...}], null and the like are
    not structured captions. Returns pretty-printed JSON (ensure_ascii=False
    so CJK stays legible).
    """
    import json
    import re

    def _object(value, source: str) -> str:
        if not isinstance(value, dict):
            raise json.JSONDecodeError("Expected a JSON object", source, 0)
        return json.dumps(value, ensure_ascii=False, indent=2)

    candidate = (text or "").strip()

    # 1) The whole reply is JSON.
    try:
        return _object(json.loads(candidate), candidate)
    except json.JSONDecodeError as e:
        if e.msg == "Expected a JSON object":
            raise

    # 2) A fenced block (```json ... ``` on their own lines).
    fence = re.search(r"^```[a-zA-Z]*[ \t]*\n(.*?)\n[ \t]*```", candidate, re.S | re.M)
    if fence:
        block = fence.group(1).strip()
        return _object(json.loads(block), block)

    # 3) Surrounding prose: the first { or [ that decodes is the reply's value
    # (prose brackets like "[x, y]" don't decode and are skipped).
    decoder = json.JSONDecoder()
    for i, ch in enumerate(candidate):
        if ch not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(candidate, i)
        except json.JSONDecodeError:
            continue
        return _object(value, candidate)
    raise json.JSONDecodeError("No JSON object found", candidate, 0)


def _looks_like_ideogram_json(text: str) -> bool:
    """True when the prompt is already a JSON object (an Ideogram structured caption).

    Used to decide between refine-in-place and convert-from-prose. Deliberately
    strict: only a bare ``{...}`` that parses as a dict counts, so ordinary prose
    that merely mentions braces isn't misread as JSON.
    """
    import json

    s = (text or "").strip()
    if not s.startswith("{") or not s.endswith("}"):
        return False
    try:
        return isinstance(json.loads(s), dict)
    except (json.JSONDecodeError, ValueError):
        return False


def _canvas_description(width: Optional[int], height: Optional[int]) -> str:
    """Human-readable canvas description for the Ideogram JSON prompt.

    Gives the model the orientation + reduced aspect ratio so it can place
    bounding boxes for the real shape. Falls back to 1:1 when size is unknown.
    """
    from math import gcd

    if not width or not height or width <= 0 or height <= 0:
        return "1:1 square canvas (exact size unknown — assume square unless the prompt implies otherwise)"

    g = gcd(width, height) or 1
    rw, rh = width // g, height // g
    if width == height:
        orient = "square"
    elif width > height:
        orient = "landscape"
    else:
        orient = "portrait"
    return f"{width}×{height}px {orient} canvas (aspect ratio {rw}:{rh})"


# Ideogram 4.6's instruction caption (its edit format): one top-level key holding these
# five fields in this order, every list entry exactly {"type", "desc"}.
_INSTRUCTION_CAPTION_KEYS = (
    "high_level_instruction",
    "content_change_instructions",
    "content_that_stay_the_same",
    "style_change_instructions",
    "style_that_stay_the_same",
)
# Spellings a writer slips into for the two "stay" lists; the model only knows Ideogram's.
_INSTRUCTION_KEY_ALIASES = {
    "content_that_stays_the_same": "content_that_stay_the_same",
    "contents_that_stay_the_same": "content_that_stay_the_same",
    "style_that_stays_the_same": "style_that_stay_the_same",
    "styles_that_stay_the_same": "style_that_stay_the_same",
}
# Key orders of Ideogram's caption of the whole image (text-to-image), as it was trained.
_CAPTION_KEYS = ("high_level_description", "style_description", "compositional_deconstruction")
_PHOTO_STYLE_KEYS = ("aesthetics", "lighting", "photo", "medium", "color_palette")
_ART_STYLE_KEYS = ("aesthetics", "lighting", "medium", "art_style", "color_palette")
_ELEMENT_KEYS = ("type", "bbox", "text", "desc", "color_palette")
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")


def _looks_like_instruction_caption(text: str) -> bool:
    """True when the prompt is already an Ideogram instruction caption (an edit in its JSON)."""
    if not _looks_like_ideogram_json(text):
        return False
    return isinstance(json.loads(text.strip()).get("instruction_caption"), dict)


def _key_ordered(obj: Dict[str, Any], keys: Sequence[str]) -> Dict[str, Any]:
    """The object with `keys` first, in that order, and any other keys after as they were."""
    return {k: obj[k] for k in [*keys, *obj] if k in obj}


def _upper_hex(palette: Any) -> Any:
    if not isinstance(palette, list):
        return palette
    return [c.upper() if isinstance(c, str) and _HEX_COLOR_RE.fullmatch(c) else c for c in palette]


def _normalize_ideogram_caption(value: Any) -> Any:
    """Put a text-to-image caption in the key order Ideogram was trained on: top level,
    style_description (photo and art-style orders differ) and each element; uppercase
    hex colors; drop aspect_ratio, which the caption doesn't carry (the canvas does)."""
    if not isinstance(value, dict) or "instruction_caption" in value:
        return value
    value = {k: v for k, v in value.items() if k != "aspect_ratio"}
    style = value.get("style_description")
    if isinstance(style, dict):
        order = _ART_STYLE_KEYS if "art_style" in style and "photo" not in style else _PHOTO_STYLE_KEYS
        style = _key_ordered(style, order)
        if "color_palette" in style:
            style["color_palette"] = _upper_hex(style["color_palette"])
        value["style_description"] = style
    composition = value.get("compositional_deconstruction")
    if isinstance(composition, dict):
        composition = _key_ordered(composition, ("background", "elements"))
        elements = composition.get("elements")
        if isinstance(elements, list):
            ordered = []
            for element in elements:
                if isinstance(element, dict):
                    element = _key_ordered(element, _ELEMENT_KEYS)
                    if "color_palette" in element:
                        element["color_palette"] = _upper_hex(element["color_palette"])
                ordered.append(element)
            composition["elements"] = ordered
        value["compositional_deconstruction"] = composition
    return _key_ordered(value, _CAPTION_KEYS)


def _parse_ideogram_caption(raw: str) -> str:
    """The reply's caption of the whole image, checked and normalized, serialized.
    Raises ValueError (json.JSONDecodeError included) when the reply lacks the shape
    Ideogram reads: a high_level_description, a style_description object, and a
    compositional_deconstruction with a background and an elements list whose entries
    are objects with a type (text elements with their text)."""
    value = json.loads(_extract_json_object(raw))
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    description = value.get("high_level_description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("no high_level_description")
    style = value.get("style_description")
    if not isinstance(style, dict) or not style:
        raise ValueError("no style_description object")
    composition = value.get("compositional_deconstruction")
    if not isinstance(composition, dict):
        raise ValueError("no compositional_deconstruction object")
    background = composition.get("background")
    if not isinstance(background, str) or not background.strip():
        raise ValueError("no compositional_deconstruction.background")
    elements = composition.get("elements")
    if not isinstance(elements, list):
        raise ValueError("compositional_deconstruction.elements is not a list")
    for element in elements:
        if not isinstance(element, dict):
            raise ValueError("an element is not an object")
        kind = element.get("type")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("an element has no type")
        text = element.get("text")
        if kind.strip() == "text" and (not isinstance(text, str) or not text.strip()):
            raise ValueError("a text element has no text")
    return json.dumps(_normalize_ideogram_caption(value), ensure_ascii=False, indent=2)


def _normalize_instruction_caption(value: Any) -> Dict[str, Any]:
    """The instruction caption in the exact shape Ideogram 4.6 was trained on: the five
    fields in order, every entry exactly type then desc (bboxes and other extras go),
    and nothing else at the top level (target_canvas goes: the tool sets the size).
    Raises ValueError when there is no usable caption: no high-level instruction, a
    field that isn't a list, or no change at all."""
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    caption = value.get("instruction_caption")
    if caption is None and "high_level_instruction" in value:
        caption = value  # the reply left off the wrapper
    if not isinstance(caption, dict):
        raise ValueError("no instruction_caption object")
    fields = {_INSTRUCTION_KEY_ALIASES.get(k, k): v for k, v in caption.items()}
    instruction = fields.get("high_level_instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("no high_level_instruction")
    out: Dict[str, Any] = {"high_level_instruction": instruction.strip()}
    for key in _INSTRUCTION_CAPTION_KEYS[1:]:
        entries = fields.get(key) or []
        if not isinstance(entries, list):
            raise ValueError(f"{key} is not a list")
        out[key] = [
            {"type": entry["type"].strip(), "desc": entry["desc"].strip()}
            for entry in entries
            if isinstance(entry, dict)
            and isinstance(entry.get("type"), str) and entry["type"].strip()
            and isinstance(entry.get("desc"), str) and entry["desc"].strip()
        ]
    if not out["content_change_instructions"] and not out["style_change_instructions"]:
        raise ValueError("no change instructions")
    return {"instruction_caption": out}


def _serialize_instruction_caption(caption: Dict[str, Any]) -> str:
    """Minified, non-ASCII kept, as Ideogram serializes its captions."""
    return json.dumps(caption, ensure_ascii=False, separators=(",", ":"))


def _parse_instruction_caption(raw: str) -> str:
    """The reply's instruction caption, normalized and serialized. Raises ValueError
    (json.JSONDecodeError included) when the reply holds no usable caption."""
    return _serialize_instruction_caption(_normalize_instruction_caption(json.loads(_extract_json_object(raw))))


def _ideogram_aspect_ratio(width: int, height: int) -> str:
    """W:H in lowest terms, clamped to 1:6..6:1, as Ideogram tells its edit writer."""
    from math import gcd

    if width > 6 * height:
        return "6:1"
    if height > 6 * width:
        return "1:6"
    d = gcd(width, height) or 1
    return f"{width // d}:{height // d}"


async def _load_ideogram_references(
    session: Any, request: IdeogramJsonRequest
) -> List[Tuple[int, str, Tuple[int, int]]]:
    """The edit's references as the tool receives them: (image number, base64 JPEG,
    (width, height)). An input that can't be shown keeps its number and is skipped
    (loading is best-effort, so does every input without a database session)."""
    references: List[Tuple[int, str, Tuple[int, int]]] = []
    ids, prepared = request.input_media_ids, request.input_image_paths
    for slot in range(max(len(ids), len(prepared))):
        media_id = ids[slot] if slot < len(ids) else None
        path = prepared[slot] if slot < len(prepared) else None
        if media_id is None and not path:
            continue
        loaded = await _load_source_image(session, media_id, prepared_path=path)
        if loaded:
            references.append((slot + 1, loaded[0], loaded[1]))
    return references


def _instruction_caption_messages(
    request: IdeogramJsonRequest,
    system_prompt: str,
    references: List[Tuple[int, str, Tuple[int, int]]],
    *,
    refine: bool,
) -> List[Dict[str, Any]]:
    """The edit writer's turn, laid out as Ideogram lays out its own: the references'
    aspect ratios, then the request, then the images labeled image 1..N."""
    count = max(request.input_image_count, *(number for number, _, _ in references), 1)
    subject = "new scene" if request.references_only else "edit request"
    lead = (
        f"Refine my Ideogram instruction caption below. The model receives {count} reference "
        f"image{'s' if count != 1 else ''}."
        if refine
        else f"Write the Ideogram instruction caption for my {subject} below. The model receives "
             f"{count} reference image{'s' if count != 1 else ''}."
    )
    if references:
        lead += " They are attached below, labeled by number."
    else:
        lead += " They can't be shown to you: describe only what the request itself says about them."
    sections = [lead]
    guidance = element_guidance_text(request.element_context, "enhance")
    if guidance:
        sections.append(guidance.strip())
    if references:
        ratios = "\n".join(
            f"  image {number}: {_ideogram_aspect_ratio(*size)}" for number, _, size in references
        )
        sections.append(f"REFERENCE IMAGE ASPECT RATIOS:\n{ratios}")
    if request.references_only:
        sections.append(
            "Compose a new shot using all images as references. There is no edit target. "
            "Keep character identities and distinctive landmarks, but use the requested camera "
            "distance and viewpoint instead of copying any reference's framing."
        )
    if (request.edit_at_resolution or request.references_only) and request.width and request.height and request.width > 0 and request.height > 0:
        # The tool edits at the requested size; otherwise it draws on image 1's shape
        # (the width and height it is sent are only a default then).
        sections.append(f"OUTPUT CANVAS: {_ideogram_aspect_ratio(request.width, request.height)}")
    sections.append(f"USER PROMPT:\n{request.prompt}")
    sections.append("Return only the JSON object.")
    content: List[Dict[str, Any]] = [{"type": "text", "text": "\n\n".join(sections)}]
    for number, image_b64, _ in references:
        content.append({"type": "text", "text": f"Image {number}:"})
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}})
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": content},
    ]


@router.post("/to-ideogram-json", response_model=IdeogramJsonResponse)
async def prompt_to_ideogram_json(
    request: IdeogramJsonRequest, session: AsyncSession = Depends(get_db_session)
):
    """
    Convert a plain-text prompt into Ideogram 4 structured JSON in a standalone per-image thread.

    Ideogram 4 is trained on structured JSON captions, so this produces better
    text rendering, layout, and style fidelity. Offered only for the Ideogram 4
    tools; runs as the final non-destructive generate-time step.

    With reference images (``input_image_count`` > 0, Ideogram 4.6) the prompt is an
    edit, written as Ideogram's instruction caption instead; ``session`` (a database
    session) lets the writer see the references.
    """
    import json
    from agent_runtime.small_calls import PlanCallError
    from llm_resolver import LLMUnavailableError, get_effective_llm_config

    try:
        llm_config = await get_effective_llm_config('tool_assistant', request.project_id)
    except LLMUnavailableError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": str(e)},
        )

    edit = request.input_image_count > 0
    lang_guidance = (
        _target_language_guidance(request.target_language, json_mode=True, instruction_caption=edit)
        if request.target_language and request.target_language.strip()
        else ""
    )
    if edit:
        # An edit: Ideogram 4.6's instruction caption. One that is already written
        # gets its wording refined in place.
        already_json = _looks_like_instruction_caption(request.prompt)
        prompt_key = (
            "ideogram_instruction_refine_system_prompt" if already_json else "ideogram_instruction_system_prompt"
        )
        system_prompt_template = get_prompt("prompt_enhancement", prompt_key)
        if not system_prompt_template:
            raise HTTPException(status_code=500, detail=f"{prompt_key} not configured")
        system_prompt = system_prompt_template.rstrip() + lang_guidance
        references = await _load_ideogram_references(session, request)
        messages = _instruction_caption_messages(request, system_prompt, references, refine=already_json)
        user_content = _trace_user_text(messages[1]["content"])
    else:
        # If the prompt is ALREADY an Ideogram JSON object, take a lighter touch:
        # enhance the wording but keep my structure, layout, and bboxes.
        # Otherwise convert prose/keywords into a fresh JSON caption.
        already_json = _looks_like_ideogram_json(request.prompt)
        prompt_key = "ideogram_json_refine_system_prompt" if already_json else "ideogram_json_system_prompt"
        system_prompt_template = get_prompt("prompt_enhancement", prompt_key)
        if not system_prompt_template:
            raise HTTPException(status_code=500, detail=f"{prompt_key} not configured")
        system_prompt = system_prompt_template.replace(
            "{canvas}", _canvas_description(request.width, request.height)
        )
        if lang_guidance:
            system_prompt = system_prompt.rstrip() + lang_guidance

        lead = (
            "Please help me refine my Ideogram 4 structured JSON caption below while keeping my structure, "
            "layout, and bounding boxes intact."
            if already_json
            else "Please help me convert my draft prompt below into an Ideogram 4 structured JSON caption "
                 "following the schema and canvas rules in your instructions."
        )
        user_content = _format_agent_task(
            lead,
            request.prompt,
            output_format="Please return only the final Ideogram JSON object inside a fenced `json` block.",
            prompt_lang="json" if already_json else "text",
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
    log.info(f"Ideogram JSON mode={'refine' if already_json else 'convert'}{' edit' if edit else ''} (standalone)")

    import prompt_improver_trace as improver_trace

    target_lang_clean = (request.target_language or "").strip() or None
    verb = 'refine' if already_json else 'convert'
    kind = "edit " if edit else ""
    ideo_mode = f"ideogram-edit-{verb}" if edit else f"ideogram-{verb}"
    ideo_label = (
        f"Ideogram JSON ({kind}{verb} → {target_lang_clean})"
        if target_lang_clean
        else f"Ideogram JSON ({kind}{verb})"
    )

    with llm_correlation_context("prompt-agent"):
        trace_entry, trace_started = improver_trace.start_call(
            scope_key=request.scope_key,
            op="ideogram_json",
            label=ideo_label,
            mode=ideo_mode,
            target_language=target_lang_clean,
            target_model="ideogram",
            llm_config=llm_config,
            system_prompt=system_prompt,
            input_prompt=request.prompt,
            request_text=user_content,
        )
        try:
            log.info("Converting prompt to Ideogram 4 JSON (standalone)")

            # The caption must have the shape Ideogram reads, which a reply can miss
            # while still being JSON: it gets a second try.
            attempts = 2
            for attempt in range(attempts):
                raw = await _complete_enhancement_text(
                    messages,
                    llm_config=llm_config,
                    max_tokens=8192,
                    temperature=0.4,
                )
                try:
                    json_prompt = _parse_instruction_caption(raw) if edit else _parse_ideogram_caption(raw)
                    break
                except ValueError as e:  # json.JSONDecodeError is a ValueError
                    log.warning(
                        "Ideogram JSON parse failed",
                        error_type=type(e).__name__,
                        attempt=attempt + 1,
                        output_chars=len(raw or ""),
                    )
                    if attempt + 1 < attempts:
                        continue
                    improver_trace.finish_call(
                        trace_entry,
                        trace_started,
                        status="error",
                        raw_response_text=raw,
                        error="The model returned invalid JSON for Ideogram.",
                        error_code="invalid_json",
                    )
                    raise HTTPException(
                        status_code=502,
                        detail="The model returned invalid JSON for Ideogram. Try again.",
                    )

            improver_trace.finish_call(
                trace_entry,
                trace_started,
                status="completed",
                response_text=json_prompt,
                raw_response_text=raw,
            )
            log.info(f"Ideogram JSON conversion successful ({len(json_prompt)} chars)")

            return IdeogramJsonResponse(json_prompt=json_prompt)

        except asyncio.CancelledError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise
        except HTTPException as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise
        except asyncio.TimeoutError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            log.error("Ideogram JSON request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMUnavailableError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise HTTPException(
                status_code=e.status_code,
                detail={"code": e.code, "message": str(e)},
            )
        except PlanCallError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise HTTPException(
                status_code=502,
                detail={"code": e.error.error_type, "message": e.error.message},
            )
        except LLMProviderHTTPError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            raise _entitlement_http_exception(e)
        except Exception as e:
            _finish_improver_trace_exc(trace_entry, trace_started, e)
            log.error(
                "Ideogram JSON error",
                error_type=type(e).__name__,
            )
            raise HTTPException(status_code=500, detail=str(e))


@router.get("/improver/trace")
async def get_prompt_improver_trace(
    scope_key: str = Query(..., min_length=1, max_length=256),
    limit: int = Query(100, ge=1, le=200),
) -> Dict[str, Any]:
    """Read-only Developer Mode inspection of Prompt Improver LLM calls for a ToolView tab scope."""
    import prompt_improver_trace as improver_trace
    from core.profile_context import get_current_profile

    improver_trace.require_developer_mode()
    cleaned = improver_trace.normalize_scope_key(scope_key)
    if not cleaned:
        raise HTTPException(status_code=400, detail="scope_key must not be empty")
    return improver_trace.inspect_scope(
        cleaned,
        profile_id=get_current_profile(),
        limit=limit,
    )

