"""Prompt enhancement routes for AI-assisted prompt editing."""
from core.logging import get_logger
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, Field
import asyncio
import json
import re
from collections import OrderedDict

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
# improve-6: a video from a start frame follows the frame where the request describes its people or place differently.
# improve-5: an edit whose images are all references is written as the new picture (input_roles).
# improve-4: every guide says never to add sexualized dress, pose or expression for a child or a teenager.
# improve-3: a model that makes no photos is named in the request too.
# improve-2: a picture is said to be a photo unless something sets another look.
IMPROVE_VERSION = "improve-6"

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


def _h3_task_guidance(
    task: Optional[str],
    duration: Optional[float],
    reference_manifest: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Exact MiniMax H3 Context-IR alignment rules for the active task."""
    seconds = max(0.0, float(duration or 0.0))
    end_time = f"{seconds:.2f}"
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
            "This is I2VA. The output MUST begin with this exact line, followed by one blank line:\n"
            "For the target video, at 0.00 seconds into the target video, <Picture 1> "
            "(from [Shot 1]) is fully referenced.\n"
            "Picture 1 already sets the style, the subjects, the place, the colors and the composition. "
            "Start Shot 1 from it by referring to what it shows, as in \"the woman in Picture 1\", "
            "then describe what changes from it: action onset, continuous development, and the result "
            "or reaction, and how the camera behaves. " + _H3_DONT_REDESCRIBE + pins
        )
    if task == "fl2va":
        return (
            "This is FL2VA. Prefer one continuous shot unless the user explicitly requests cuts. The "
            "output MUST begin with an alignment line in exactly this form, followed by one blank line:\n"
            "How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns "
            f"with the 0.00-second mark of the target video; Picture 2 (from Shot N) aligns with the {end_time}-second mark of the target video.\n"
            "Replace N with the actual final shot number (normally 1). Describe the observable path from "
            "Picture 1 through intermediate changes until pose, objects, composition, camera, and lighting "
            "land on Picture 2 at the end; do not merely describe two static images. "
            + _H3_DONT_REDESCRIBE + pins
        )
    if task == "l2va":
        return (
            "This is L2VA. The output MUST begin with an alignment line in exactly this form, followed by one blank line:\n"
            "How the reference pictures align with the target video — <Picture 1> (from [Shot N]) "
            f"aligns with the {end_time}-second mark of the target video.\n"
            "Replace N with the actual final shot number. Infer a plausible preceding state and describe "
            "a continuous path that converges on Picture 1's exact final composition. "
            + _H3_DONT_REDESCRIBE + pins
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


def _h3_pinned_sound(reference_manifest: Optional[List[Dict[str, Any]]]) -> List[Tuple[float, float]]:
    """(start, end) seconds of every span whose sound is pinned without a picture."""
    spans = []
    for item in reference_manifest or []:
        if item.get("kind") == "keyframe" and item.get("picture") is False:
            at = float(item.get("at") or 0.0)
            spans.append((at, at + float(item.get("length") or 0.0)))
    return spans


def _h3_dialogue_guidance(prompt: str, reference_manifest: Optional[List[Dict[str, Any]]] = None) -> str:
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
    audio_conditioned: bool = False, audio_disabled: bool = False, marked: bool = False,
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
    ⟦marked⟧ values, the user's choices, to be copied exactly.
    """
    bullets: List[str] = []
    if marked:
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
        if audio_disabled:
            bullets.append(
                '- Quoted dialogue (e.g. she says, "..."): keep the words exactly as written and '
                "attribute them to the speaker as a visible performance cue, but do not claim the "
                "audio-disabled model will voice them."
            )
        elif audio_conditioned:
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
    if re.search(r"\{[^{}]+\}", prompt):
        bullets.append("- {a|b|c} and {{name}} wildcards: keep the braces and structure intact.")
    if any(line.lstrip().startswith("#") for line in prompt.splitlines()):
        bullets.append(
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
    """The trigger words and notes of the LoRAs that are on for this image.
    keyword_mode: a tag list, where a trigger word is its own tag, not part of a sentence."""
    useful = [lo for lo in lora_context or [] if (lo.get("trigger_words") or (lo.get("notes") or "").strip())]
    if not useful:
        return ""  # nothing the prompt needs: LoRAs work by being on
    lines = []
    for lora in useful:
        words = ", ".join(f'"{w}"' for w in lora.get("trigger_words") or []) or "none"
        notes = (lora.get("notes") or "").strip() or "none"
        lines.append(f"- {lora.get('name')}: trigger words {words}; notes: {notes}")
    placing = (
        " Each trigger word is a tag of its own, near the start." if keyword_mode else
        " Write a grammatical sentence around it, as you would around a name: \"photo of sks man at a "
        "market\" stays \"photo of sks man at a market.\" with the next sentence saying what he does (\"He "
        "chooses apples at a stall.\"), or becomes \"photo of sks man choosing apples at a market\"; never "
        "\"photo of sks man walks through a market\"."
    )
    return (
        "\n\nLoRAs (add-on model weights) are switched on for this image. They work by being on: their "
        "names are not prompt text, so never write a LoRA's name. Put each trigger word below into the prompt "
        "exactly as written." + placing + " A LoRA without trigger words needs nothing in the prompt. The "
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
            if img.mode != "RGB":
                img = img.convert("RGB")
            if max(img.size) > max_size:
                img.thumbnail((max_size, max_size))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=90)
            return base64.b64encode(buffer.getvalue()).decode("utf-8")
        finally:
            img.close()
    except Exception as e:
        log.warning(f"improve: could not load source image {media_id or prepared_path}: {e}")
        return None


class Message(BaseModel):
    role: str  # "user" or "assistant"
    content: str


class EnhancePromptRequest(BaseModel):
    prompt: str
    feedback: str
    conversation_history: List[Message] = []
    human_edited: bool = False  # True if user manually edited the prompt since last AI response
    previous_prompt: Optional[str] = None  # The prompt before human edits (for diff context)
    # Project whose model override should apply, when the editor is scoped
    # to one. Absent -> the profile's Tool Assistant setting.
    project_id: Optional[int] = None
    # The editor's conversation: on a plan that keeps conversations, its thread
    # (ended with POST /api/prompt/agent/end). Absent -> nothing is kept.
    session_id: Optional[str] = None


class EnhancePromptResponse(BaseModel):
    enhanced_prompt: str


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


class IdeogramJsonResponse(BaseModel):
    json_prompt: str


# --- 2-Phase Auto-Improve Models ---

MAX_CONTEXT_TOKENS = 3000  # Model has 4096, leave ~1000 for response
CHARS_PER_TOKEN = 4  # Rough estimate


def trim_messages_to_fit(messages: list, max_tokens: int = MAX_CONTEXT_TOKENS) -> list:
    """Trim conversation history to fit within context window, keeping system + recent messages."""
    if not messages:
        return messages

    max_chars = max_tokens * CHARS_PER_TOKEN

    # Always keep system message (first) and current user message (last)
    if len(messages) <= 2:
        return messages

    system_msg = messages[0]
    current_msg = messages[-1]
    history = messages[1:-1]

    # Calculate space used by required messages
    required_chars = len(system_msg.get('content', '')) + len(current_msg.get('content', ''))

    # Add history from most recent, working backwards
    available_chars = max_chars - required_chars
    kept_history = []

    for msg in reversed(history):
        msg_chars = len(msg.get('content', ''))
        if available_chars >= msg_chars:
            kept_history.insert(0, msg)
            available_chars -= msg_chars
        else:
            break

    return [system_msg] + kept_history + [current_msg]


@router.post("/enhance", response_model=EnhancePromptResponse)
async def enhance_prompt(request: EnhancePromptRequest):
    """
    Enhance or modify an image generation prompt using AI.

    Takes the current prompt, user feedback, and conversation history
    to generate an improved prompt.
    """
    from llm_resolver import LLMUnavailableError, get_effective_llm_config

    try:
        llm_config = await get_effective_llm_config('tool_assistant', request.project_id)
    except LLMUnavailableError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": str(e)},
        )

    # Build messages array for the LLM
    messages = [
        {"role": "system", "content": get_prompt("prompt_enhancement", "system_prompt")}
    ]

    # Add conversation history
    history = [{"role": msg.role, "content": msg.content} for msg in request.conversation_history]
    messages += history

    # Build the current user message with clear delimiters
    # Use XML-style tags to clearly delineate the prompt boundaries
    if request.feedback.strip():
        if request.human_edited and request.previous_prompt:
            # Show before/after so model doesn't resurrect deleted content
            user_content = f"""The user manually edited the prompt. Here is the before/after:

<previous_prompt>
{request.previous_prompt}
</previous_prompt>

<prompt>
{request.prompt}
</prompt>

IMPORTANT: The user's edits are INTENTIONAL. If they removed something, do NOT add it back. Work from <prompt>, not <previous_prompt>.

<feedback>{request.feedback}</feedback>"""
        else:
            user_content = f"""<prompt>
{request.prompt}
</prompt>

<feedback>{request.feedback}</feedback>"""
    else:
        # No feedback - just improve the prompt
        user_content = f"""Please improve this prompt:

<prompt>
{request.prompt}
</prompt>"""

    messages.append({"role": "user", "content": user_content})

    # Trim to fit context window
    messages = trim_messages_to_fit(messages)

    # On a plan that keeps conversations, the request goes on in the conversation's thread and sends
    # only the new message; when that session is gone, the model or connection changed, or it holds
    # other turns than the editor's, one self-contained message takes the conversation's place.
    import llm_threads

    system_prompt = messages[0]["content"]
    thread_key, agent_thread = _agent_thread(request.session_id)
    thread = agent_thread.thread
    if not _thread_goes_on(agent_thread, llm_config, history) and history:
        messages = _enhance_summary_request(history, system_prompt, user_content)

    async def _complete(messages: list) -> str:
        with llm_threads.using(thread):
            return await llm_complete_text(
                config=llm_config,
                messages=messages,
                max_tokens=8192,
                temperature=0.7,
            )

    with llm_correlation_context("prompt-agent"):
        try:
            # Calculate approximate input size for logging
            total_input_chars = sum(len(m.get('content', '')) for m in messages)
            log.info(f"Starting enhancement - {len(messages)} messages, ~{total_input_chars} input chars")

            try:
                enhanced_prompt = await _complete(messages)
            except llm_threads.ThreadLost:
                # The plan lost the conversation's session: once more, self-contained.
                log.info("Prompt enhancement: the plan's session ended; continuing in a new one")
                enhanced_prompt = await _complete(_enhance_summary_request(history, system_prompt, user_content))

            if not (enhanced_prompt or "").strip():
                # A reply with no prompt in it: keep the user's prompt; the next request starts afresh.
                log.warning("Prompt enhancement: the model returned no prompt; keeping the current one")
                thread.end()
                return EnhancePromptResponse(enhanced_prompt=request.prompt)

            _note_reply(agent_thread, history, enhanced_prompt)
            log.info(f"Enhancement complete - output: {len(enhanced_prompt)} chars")

            return EnhancePromptResponse(enhanced_prompt=enhanced_prompt)

        except asyncio.TimeoutError:
            log.error("Prompt enhancement request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMProviderHTTPError as e:
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            raise _entitlement_http_exception(e)
        except LLMUnavailableError as e:
            # A plan that couldn't answer (limit, signed out, not installed): its typed error.
            raise HTTPException(status_code=e.status_code, detail={"code": e.code, "message": str(e)})
        except Exception as e:
            log.error(
                "Prompt enhancement error",
                error_type=type(e).__name__,
            )
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            if thread_key is None:
                thread.end()   # a request with no conversation id: its thread ends with it


_FEEDBACK_RE = re.compile(r"<feedback>(.*?)</feedback>", re.DOTALL)


def _enhance_summary_request(history: List[dict], system_prompt: str, user_content: str) -> List[dict]:
    """One self-contained message in place of an /enhance conversation a plan's session no longer
    holds: the changes asked for so far, then the latest request with the current prompt."""
    asked = []
    for m in history:
        if m.get("role") != "user":
            continue
        found = _FEEDBACK_RE.search(str(m.get("content") or ""))
        asked.append(found.group(1).strip() if found else "Improve the prompt")
    text = "We've been refining this prompt together."
    if asked:
        text += (" Changes asked for so far, oldest first (the current prompt already reflects them):\n"
                 + "\n".join(f"- {a}" for a in asked if a))
    text += "\n\n" + user_content
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": text}]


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
            request.h3_task, request.h3_duration, request.h3_reference_manifest
        )
    )
    system_prompt = system_prompt.replace(
        "{h3_audio_guidance}", _h3_audio_guidance(request.h3_generate_audio)
    )
    system_prompt = system_prompt.replace(
        "{h3_dialogue_guidance}", _h3_dialogue_guidance(request.prompt, request.h3_reference_manifest)
    )
    system_prompt = system_prompt.replace(
        "{protected_text_guidance}",
        _protected_text_guidance(
            request.prompt,
            keyword_mode=(mode == "keyword"),
            marked=request.marked,
            cinematography=(mode in {"cinematography", "minimax-h3", "ltx-2.5"}),
            audio_conditioned=request.audio_conditioned,
            audio_disabled=(mode == "minimax-h3" and not request.h3_generate_audio),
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


@router.post("/improve", response_model=ImprovePromptResponse)
async def improve_prompt(request: ImprovePromptRequest, session: AsyncSession = Depends(get_db_session)):
    """
    Auto-improve an image generation prompt using AI.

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
    # the typed one, so it asks here. A request that describes a new picture of
    # what the images show is written as that picture, not as an edit.
    roles: Optional[List[InputRole]] = None
    if request_mode in _EDIT_MODES and request.input_image_count > 0:
        roles = from_json(request.input_roles)
        if roles is None or len(roles) != request.input_image_count:
            with llm_correlation_context("prompt-agent"):
                roles = await classify_input_roles(
                    prompt=request.prompt, instructions=request.instructions,
                    count=request.input_image_count, llm_config=llm_config)
    system_prompt, source_images_b64, mode = await style_guide(
        request, session, fill=request.level == "off", roles=roles)
    references = request_mode in _EDIT_MODES and mode not in _EDIT_MODES
    # Said in the request to a text-to-image guide that is drawing from references.
    t2i = "reference-guided" if references else "text-to-image"
    refs_note = " The image model also receives the reference images the guide lists." if references else ""
    roles_line = "" if references else _roles_line(request_mode, roles)
    max_tokens = (improve_max_tokens(fitted_target(length_target(mode, request.level, family), request.prompt))
                  if request.level else 8192)
    log.info(
        f"Prompt improve mode={mode} images={len(source_images_b64)} "
        f"audio_conditioned={request.audio_conditioned}"
    )

    # Build the user message
    if mode == "minimax-h3":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            f"Rewrite this request as MiniMax H3 {str(request.h3_task or 't2va').upper()} "
            f"Context-IR for a {float(request.h3_duration or 0):.2f}-second target video. "
            "Return only the final model prompt:\n\n"
            f"{request.prompt}{instr}"
        )
    elif mode in ("minimax-h3-image", "minimax-h3-image-edit"):
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        task = "reference-image edit" if mode.endswith("-edit") else "text-to-image"
        user_content = (
            f"Rewrite this MiniMax H3 Image {task if not references else 'reference-guided'} request.{refs_note} "
            f"Return only the finished-image caption:\n\n{request.prompt}{instr}{roles_line}"
        )
    elif mode == "qwen-image-2.1-edit":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            f"Rewrite this Qwen-Image-2.1 edit request. The model receives "
            f"{_qwen_image_refs_phrase(request.input_image_count)}"
            + (" (attached below, labeled)" if source_images_b64 else "")
            + ". Return only the final model prompt:\n\n"
            f"{request.prompt}{instr}{roles_line}"
        )
    elif mode == "qwen-image-2.1":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            f"Rewrite this request as a Qwen-Image-2.1 {t2i} prompt.{refs_note} "
            f"Return only the final model prompt:\n\n{request.prompt}{instr}"
        )
    elif mode == "flux3-klein-edit":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            f"Rewrite this FLUX.3 Klein edit request. The model receives "
            f"{_flux3_image_refs_phrase(request.input_image_count)}"
            + (" (attached below, labeled)" if source_images_b64 else "")
            + ". Return only the final model prompt:\n\n"
            f"{request.prompt}{instr}{roles_line}"
        )
    elif mode == "flux3-klein":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            f"Rewrite this request as a FLUX.3 Klein {t2i} caption.{refs_note} "
            f"Return only the final model prompt:\n\n{request.prompt}{instr}"
        )
    elif mode == "ltx-2.5":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        frame_context = (
            " The attached image is the exact first frame; ground the opening composition in it."
            if source_images_b64 else ""
        )
        user_content = (
            "Rewrite this request as an LTX-2.5 audiovisual caption."
            f"{frame_context} Return only the final model prompt:\n\n{request.prompt}{instr}"
        )
    elif source_images_b64:
        # i2v: the attached frame is reference; the user's text is direction for
        # the clip, to be turned into motion/camera — not a prompt to "improve".
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            "The image is the first frame. Here is the user's direction for the clip — "
            f"turn it into shot direction (motion and camera):\n\n{request.prompt}{instr}"
        )
    elif mode == "edit":
        # The user's text is an instruction applied to the input image(s) the model
        # already sees — refine it as an edit instruction, not a scene description.
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = f"Refine this image-edit instruction:\n\n{request.prompt}{instr}{roles_line}"
    elif mode in ("prose", "krea-2"):
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            "Rewrite this image request as a concrete visual description. Add only concrete "
            "things the picture is missing, and keep the original intent. Keep its people exactly as they "
            "are: add no one, and never write that someone is absent. Write about light only if the request "
            "names where it comes from. " + _medium_line(request.model, tags=False) + refs_note + " "
            "Return only the rewritten prompt:\n\n"
            f"{request.prompt}{instr}"
        )
    elif mode == "keyword":
        instr = (f"\n\nAdditional instructions: {request.instructions.strip()}"
                 if request.instructions and request.instructions.strip() else "")
        user_content = (
            "Rewrite this image request as a tag list for a tag-based image model. Keep every stated detail "
            "and every marked value, and add the concrete tags the picture is missing. Keep its people exactly "
            "as they are and add no one. " + _medium_line(request.model, tags=True) + " "
            f"Return only the tag list:\n\n{request.prompt}{instr}"
        )
    elif request.instructions and request.instructions.strip():
        user_content = f"Please improve this prompt according to these instructions:\n\nInstructions: {request.instructions}\n\nPrompt:\n{request.prompt}"
    else:
        user_content = f"Please improve this prompt with a light touch:\n\n{request.prompt}"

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

    with llm_correlation_context("prompt-agent"):
        try:
            log.info(f"Sending prompt improve request")
            original_messages = messages

            for attempt in range(3):
                improved_prompt = await llm_complete_text(
                    config=llm_config,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=0.7,
                )

                # Strip placeholder tokens the input never supplied.
                improved_prompt = _strip_hallucinated_placeholders(improved_prompt, request.prompt)
                if not improved_prompt.strip():
                    raise HTTPException(status_code=502, detail={
                        "code": "prompt_enhancement_failed",
                        "message": "The tool assistant returned an empty prompt. Generation was not started. "
                                   "Retry or check the Tool Screen model in Settings.",
                    })
                # A prompt that needs nothing comes back unchanged on purpose.
                if request.level or " ".join(improved_prompt.split()) != " ".join(request.prompt.split()):
                    break
                log.warning("Prompt improve returned unchanged text", attempt=attempt + 1)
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
                    "Rewrite feedback: the previous answer repeated the input. "
                    "Perform the rewrite using different wording. For a sparse request, "
                    "add concrete visual or sensory details appropriate to the requested medium. "
                    "For a detailed prompt, rephrase its sentences while retaining every specific "
                    "subject, color, material, number, action, and spatial relationship. "
                    "Preserve protected text and required model formatting. Return only the rewritten prompt."
                )
                original_user = original_messages[-1]["content"]
                retry_user = (
                    f"{original_user}\n\n{feedback}" if isinstance(original_user, str)
                    else [*original_user, {"type": "text", "text": feedback}]
                )
                messages = [*original_messages[:-1], {"role": "user", "content": retry_user}]

            log.info(f"Prompt improve successful ({len(improved_prompt)} chars)")

            return ImprovePromptResponse(improved_prompt=improved_prompt)

        except HTTPException:
            raise
        except asyncio.TimeoutError:
            log.error("Prompt improve request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMProviderHTTPError as e:
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            raise _entitlement_http_exception(e)
        except Exception as e:
            log.error(
                "Prompt improve error",
                error_type=type(e).__name__,
            )
            raise HTTPException(status_code=500, detail=str(e))


@router.post("/translate", response_model=TranslatePromptResponse)
async def translate_prompt(request: TranslatePromptRequest):
    """
    Translate an image generation prompt into a target language using AI.

    Preserves verbatim [brackets], placeholder tokens, wildcard syntax, and
    comments — only the natural-language description is translated. This runs as
    a non-destructive generate-time step (after auto-improve), so the editor text
    is untouched.
    """
    from llm_resolver import LLMUnavailableError, get_effective_llm_config

    if not request.target_language.strip():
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
    system_prompt = system_prompt_template.replace("{target_language}", request.target_language.strip())

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": request.prompt},
    ]

    with llm_correlation_context("prompt-agent"):
        try:
            log.info(f"Translating prompt -> {request.target_language}")

            translated_prompt = await llm_complete_text(
                config=llm_config,
                messages=messages,
                max_tokens=8192,
                temperature=0.3,
            )

            log.info(f"Prompt translate successful ({len(translated_prompt)} chars)")

            return TranslatePromptResponse(translated_prompt=translated_prompt.strip())

        except asyncio.TimeoutError:
            log.error("Prompt translate request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMProviderHTTPError as e:
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            raise _entitlement_http_exception(e)
        except Exception as e:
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


@router.post("/to-ideogram-json", response_model=IdeogramJsonResponse)
async def prompt_to_ideogram_json(request: IdeogramJsonRequest):
    """
    Convert a plain-text prompt into Ideogram 4.0 structured JSON format.

    Ideogram 4 is trained on structured JSON captions, so this produces better
    text rendering, layout, and style fidelity. Offered only for the Ideogram 4
    tool; runs as the final non-destructive generate-time step.
    """
    import json
    from llm_resolver import LLMUnavailableError, get_effective_llm_config

    try:
        llm_config = await get_effective_llm_config('tool_assistant', request.project_id)
    except LLMUnavailableError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": str(e)},
        )

    # If the prompt is ALREADY an Ideogram JSON object, take a lighter touch:
    # enhance the wording but keep the user's structure, layout, and bboxes.
    # Otherwise convert prose/keywords into a fresh JSON caption.
    already_json = _looks_like_ideogram_json(request.prompt)
    prompt_key = "ideogram_json_refine_system_prompt" if already_json else "ideogram_json_system_prompt"
    system_prompt_template = get_prompt("prompt_enhancement", prompt_key)
    if not system_prompt_template:
        raise HTTPException(status_code=500, detail=f"{prompt_key} not configured")
    system_prompt = system_prompt_template.replace(
        "{canvas}", _canvas_description(request.width, request.height)
    )
    log.info(f"Ideogram JSON mode={'refine' if already_json else 'convert'}")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": request.prompt},
    ]

    with llm_correlation_context("prompt-agent"):
        try:
            log.info("Converting prompt to Ideogram 4 JSON")

            raw = await llm_complete_text(
                config=llm_config,
                messages=messages,
                max_tokens=8192,
                temperature=0.4,
            )

            try:
                json_prompt = _extract_json_object(raw)
            except json.JSONDecodeError as e:
                log.error(
                    "Ideogram JSON parse failed",
                    error_type=type(e).__name__,
                    output_chars=len(raw or ""),
                )
                raise HTTPException(
                    status_code=502,
                    detail="The model returned invalid JSON for Ideogram. Try again.",
                )

            log.info(f"Ideogram JSON conversion successful ({len(json_prompt)} chars)")

            return IdeogramJsonResponse(json_prompt=json_prompt)

        except HTTPException:
            raise
        except asyncio.TimeoutError:
            log.error("Ideogram JSON request timed out")
            raise HTTPException(status_code=504, detail="Request timed out")
        except LLMProviderHTTPError as e:
            raise _provider_http_exception(e) from e
        except EntitlementError as e:
            raise _entitlement_http_exception(e)
        except Exception as e:
            log.error(
                "Ideogram JSON error",
                error_type=type(e).__name__,
            )
            raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Prompt-editor mini-agent (tool-calling)
# ---------------------------------------------------------------------------

class AgentToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # raw JSON string


class AgentStepRequest(BaseModel):
    # OpenAI-style message dicts the frontend maintains for the run:
    #   {"role": "user", "content": str, "screen_edits"?: [{field, before, after}]}
    #   {"role": "assistant", "content": str|None, "tool_calls": [...]}
    #   {"role": "tool", "tool_call_id": str, "content": str}
    conversation_history: List[dict] = []
    # Live snapshot of the editor screen, refreshed every step.
    state_context: dict = {}
    # Per-request thinking toggle. Off by default: this is a fast, tool-driven
    # editor agent, and on a think-by-default endpoint (e.g. a Qwen3 reasoner)
    # leaving it on makes every trivial step spend seconds on scratchpad and can
    # blow the token budget on reasoning alone — returning empty content, a
    # silent no-op. Callers opt in explicitly when they want the model to reason.
    thinking: bool = False
    # Stable id for the whole editor conversation, for caching + trace grouping.
    session_id: Optional[str] = None
    # Dev-mode diagnostic: when true, the response carries a `debug` trace
    # (resolved model/api_base, the full message list sent to the LLM, and the
    # raw response text) so a failed/refused step can be copied into a bug report.
    debug: bool = False
    # Project whose model override should apply, when the editor is scoped
    # to one. Absent -> the profile's Tool Assistant setting.
    project_id: Optional[int] = None


class AgentStepResponse(BaseModel):
    message: str
    tool_calls: List[AgentToolCall] = []
    thinking: Optional[str] = None
    # True when this step produced no tool calls and its text reads as a
    # textual refusal (see refusal_detection.is_refusal) rather than a normal
    # final reply.
    refused: bool = False
    debug: Optional[dict] = None


# vLLM reports its enforced window in the 400 body when the configured window
# is stale.  Remember that smaller cap for the lifetime of this backend process
# so one mismatch costs at most one rejected request and later turns compact
# before they reach the endpoint.  The key never leaves this process or enters
# a prompt/cache prefix.
_PROMPT_AGENT_CONTEXT_CAPS: dict[tuple[str, str], int] = {}
_CONTEXT_LIMIT_PATTERNS = (
    re.compile(r"maximum context length is\s*([\d,]+)\s*tokens", re.IGNORECASE),
    re.compile(r"max(?:imum)?[_ -]?model[_ -]?len(?:gth)?[^\d]{0,20}([\d,]+)", re.IGNORECASE),
)


def _prompt_agent_context_key(config) -> tuple[str, str]:
    return (
        str(config.get_api_base() or "").rstrip("/"),
        str(config.get_model() or ""),
    )


def _reported_provider_context_limit(exc: Exception) -> Optional[int]:
    """Extract a provider-enforced context window from a rejected response."""
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) not in {400, 413, 422}:
        return None
    try:
        body = response.text or ""
    except Exception:
        return None
    for pattern in _CONTEXT_LIMIT_PATTERNS:
        match = pattern.search(body)
        if not match:
            continue
        try:
            limit = int(match.group(1).replace(",", ""))
        except (TypeError, ValueError):
            continue
        if limit >= 1024:
            return limit
    return None


def _prompt_agent_max_tokens(max_context_tokens: int) -> int:
    """Keep reasoning headroom without claiming most of a small window."""
    from agent.v2.conversation import response_reserve

    reserve = response_reserve(max_context_tokens)
    return min(max(reserve, 16_384), max(reserve, max_context_tokens // 4))


_SCREEN_EDIT_LABELS = {"prompt": "prompt", "instructions": "Instructions"}


def _render_screen_edits(message: dict) -> dict:
    """Write the user's hand edits into their turn, as the model should read them.

    The conversation otherwise records only the agent's own edits, so its old
    tool calls are the most prominent copy of text the user has since replaced
    or cleared. The note stays on this turn for the rest of the conversation
    (deterministic, so the history prefix stays cache-stable).
    """
    rendered = dict(message)
    edits = rendered.pop("screen_edits", None)
    notes = []
    for edit in edits or []:
        label = _SCREEN_EDIT_LABELS.get(edit.get("field"))
        if not label:
            continue
        before, after = edit.get("before", ""), edit.get("after", "")
        if after.strip():
            notes.append(
                f"Since you last acted, the user changed the {label} themselves. That was "
                f"deliberate. What's there now replaces every earlier version in this "
                f"conversation: work from it, and don't bring back anything they removed "
                f"unless they ask for it.\n"
                f"Before: {json.dumps(before, ensure_ascii=False)}\n"
                f"Now: {json.dumps(after, ensure_ascii=False)}"
            )
        else:
            notes.append(
                f"Since you last acted, the user emptied the {label} themselves. That was "
                f"deliberate: the old text is gone, so don't copy any of it from earlier in "
                f"this conversation. Write only what this message asks for into the {label}, "
                f"even if that's just a fragment. They're drafting: writing it is the whole "
                f"request, unless they say to generate."
            )
    if notes:
        note = "\n\n".join(notes)
        rendered["content"] = f"<system-reminder>\n{note}\n</system-reminder>\n\n{message.get('content') or ''}"
    return rendered


def _prepare_prompt_agent_request(
    *,
    conversation_history: List[dict],
    system_prompt: str,
    reminders: List[str],
    tools: List[dict],
    max_context_tokens: int,
) -> tuple[List[dict], int]:
    """Build one cache-friendly, context-bounded ToolView LLM request.

    Stable data stays stable and first: system prompt, tool schemas, then old
    conversation turns.  Volatile editor state and time are injected only on
    the final user message after compaction.  Tool definitions count toward
    the provider's input even though they are outside ``messages``.
    """
    from agent.v2.conversation import (
        _apply_token_budget_strict,
        _estimate_tokens,
        _inject_last_user_context,
    )

    max_context_tokens = max(1024, int(max_context_tokens))
    max_tokens = _prompt_agent_max_tokens(max_context_tokens)
    fixed = _estimate_tokens([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(reminders)},
    ])
    # Function definitions are serialized outside the messages list but vLLM
    # tokenizes them as part of the prompt.  Match the main chat agent's
    # conservative JSON-size estimate and retain the shared 20% safety margin.
    tools_overhead = len(json.dumps(tools)) // 4 if tools else 0
    history_budget = max(
        0,
        int(max_context_tokens * 0.80)
        - fixed["total"]
        - tools_overhead
        - max_tokens,
    )

    messages = [{"role": "system", "content": system_prompt}]
    messages += [_render_screen_edits(message) for message in conversation_history]
    messages = _apply_token_budget_strict(messages, budget=history_budget)
    _inject_last_user_context(messages, reminders)
    return messages, max_tokens


# The assistant's conversations on a plan that keeps them (Claude, Antigravity): one thread per
# conversation the editor names (its session_id), so each step sends the plan only what is new.
PROMPT_AGENT_THREADS_MAX = 64
_PROMPT_AGENT_THREADS: "OrderedDict[tuple[str, str], _AgentThread]" = OrderedDict()


class _AgentThread:
    def __init__(self) -> None:
        import llm_threads

        self.thread = llm_threads.Thread()
        self.replies = 0   # the editor's assistant messages this thread's session holds replies for
        self.last_reply: Optional[tuple] = None   # the session's own latest reply, as the editor sends it back
        self.route: Optional[tuple] = None   # where the conversation's last step ran


def _route_of(config) -> tuple:
    """Where a step runs: its kind of connection, the connection and the model."""
    return (str(getattr(config, "provider_kind", "") or ""), str(getattr(config, "model_route_id", "") or "")
            or str(getattr(config, "url", "") or ""), str(getattr(config, "model", "") or ""))


def _reply_mark(content: Optional[str], call_ids: list) -> tuple:
    return ((content or "").strip(), tuple(str(i) for i in call_ids))


def _last_reply_mark(history: List[dict]) -> Optional[tuple]:
    last = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
    if last is None:
        return None
    return _reply_mark(last.get("content"), [c.get("id") for c in (last.get("tool_calls") or [])])


def _thread_goes_on(agent_thread: "_AgentThread", config, history: List[dict]) -> bool:
    """Whether this step goes on in the conversation's kept session. When it doesn't, the thread
    ends, and the caller sends one self-contained message in place of the conversation."""
    thread = agent_thread.thread
    route = _route_of(config)
    if agent_thread.route is not None and agent_thread.route != route:
        # Another model or connection took a step: what the kept session holds is no longer the conversation.
        thread.end()
    agent_thread.route = route
    replies = sum(1 for m in history if m.get("role") == "assistant")
    # Go on only when every reply in the editor's conversation came from this session, the latest one last.
    goes_on = thread.continues(config) and (not thread.held or (
        agent_thread.replies == replies and agent_thread.last_reply == _last_reply_mark(history)))
    if not goes_on:
        thread.end()
    return goes_on


def _note_reply(agent_thread: "_AgentThread", history: List[dict], content: Optional[str],
                call_ids: Sequence = ()) -> None:
    """The session's reply to this step, as the editor will send it back next time."""
    if agent_thread.thread.held:
        agent_thread.replies = sum(1 for m in history if m.get("role") == "assistant") + 1
        agent_thread.last_reply = _reply_mark(content, list(call_ids))


def end_agent_conversation(session_id: str) -> bool:
    """The editor started over or went away: its conversation's thread ends (its kept session is removed)."""
    from core.profile_context import get_current_profile

    entry = _PROMPT_AGENT_THREADS.pop((str(get_current_profile() or ""), str(session_id)), None)
    if entry is None:
        return False
    entry.thread.end()
    return True


def _agent_thread(session_id: Optional[str]) -> tuple[Optional[tuple[str, str]], "_AgentThread"]:
    """The conversation's thread (a new one for a step with no session id: it ends with the step)."""
    if not session_id:
        return None, _AgentThread()
    from core.profile_context import get_current_profile

    key = (str(get_current_profile() or ""), str(session_id))
    entry = _PROMPT_AGENT_THREADS.get(key)
    if entry is None:
        entry = _PROMPT_AGENT_THREADS[key] = _AgentThread()
        while len(_PROMPT_AGENT_THREADS) > PROMPT_AGENT_THREADS_MAX:
            _, old = _PROMPT_AGENT_THREADS.popitem(last=False)
            old.thread.end()
    _PROMPT_AGENT_THREADS.move_to_end(key)
    return key, entry


def _summary_request(conversation_history: List[dict], system_prompt: str, reminders: List[str]) -> List[dict]:
    """One self-contained message in place of a conversation a plan's session no longer holds: the
    latest request and what was already done for it; the editor's state rides along as usual."""
    from agent.v2.conversation import _inject_last_user_context

    last = max((i for i, m in enumerate(conversation_history) if m.get("role") == "user"), default=-1)
    request = _render_screen_edits(conversation_history[last]) if last >= 0 else {"content": ""}
    names = {str(c.get("id") or ""): str((c.get("function") or {}).get("name") or "")
             for m in conversation_history[last + 1:] if m.get("role") == "assistant"
             for c in m.get("tool_calls") or []}
    done = [f"- {names.get(str(m.get('tool_call_id') or ''), 'tool')}: {m.get('content') or ''}"
            for m in conversation_history[last + 1:] if m.get("role") == "tool"]
    text = ("We've been working on this prompt together; the editor's current state is above, so pick up "
            "from it.\n\n" + str(request.get("content") or ""))
    if done:
        text += "\n\nWhat you already did for this request:\n" + "\n".join(done)
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": text}]
    _inject_last_user_context(messages, reminders)
    return messages


class AgentEndRequest(BaseModel):
    session_id: str


@router.post("/agent/end")
async def end_prompt_agent_conversation(request: AgentEndRequest) -> dict:
    """The editor's conversation is over (/clear, a new prompt, the screen closed): its thread ends."""
    return {"ended": end_agent_conversation(request.session_id)}


@router.post("/agent/step", response_model=AgentStepResponse)
async def agent_step(request: AgentStepRequest):
    """One step of the prompt-editor mini-agent.

    Stateless: the frontend owns the conversation and executes tool calls. We
    resolve the agent-fast model, inject a fresh live-state snapshot, trim the
    middle of the history to the real context window, and return the model's
    next assistant message (text + tool_calls).
    """
    from llm import llm_completion, QuotaExceededError, ContentFilteredError, EntitlementError
    from llm_resolver import LLMUnavailableError, get_effective_llm_config
    from prompt_agent_tools import TOOL_SCHEMAS
    # Reuse the shared agent LLM infrastructure — thinking options, output
    # reserve, drop-the-middle compaction, and last-user-message reminder
    # injection are all the same helpers the v2 agent uses.
    from agent.v2.llm_options import agent_llm_options

    try:
        llm_config = await get_effective_llm_config('tool_assistant', request.project_id)
    except LLMUnavailableError as e:
        raise HTTPException(status_code=e.status_code, detail={"code": e.code, "message": str(e)})

    system_prompt = get_prompt("prompt_enhancement", "agent_system_prompt")
    if not system_prompt:
        raise HTTPException(status_code=500, detail="agent_system_prompt not configured")

    # The live screen state rides as a <system-reminder> on the LAST user message
    # (the established pattern — see system_reminders.py), NOT a second system
    # message. This keeps the system prompt prefix stable for caching, keeps the
    # volatile state at the tail, and never persists it into stored history.
    #
    # Skill guidance (bodies of installed skills targeting this tool, computed
    # by the frontend alongside the rest of state_context) is markdown, not
    # state — pop it out of the JSON snapshot and deliver it as its own
    # reminder so it reads as instructions rather than data.
    state_context = dict(request.state_context)
    skill_guidance = None
    notes = state_context.get("notes")
    if isinstance(notes, dict) and notes.get("skill_guidance"):
        notes = dict(notes)
        skill_guidance = str(notes.pop("skill_guidance"))
        state_context["notes"] = notes
    # Attached elements: their placements stay in the state; their instructions read as guidance.
    element_guidance = ""
    active = state_context.get("active_elements")
    if isinstance(active, dict):
        element_guidance = element_guidance_text(active, "tool_agent").strip()
        state_context["active_elements"] = {
            k: v for k, v in active.items() if k not in ("guidance",)
        } | {"elements": [
            {k: v for k, v in e.items() if k != "instructions"}
            for e in active.get("elements") or [] if isinstance(e, dict)
        ]}
    state_json = json.dumps(state_context, ensure_ascii=False, indent=2)
    state_reminder = (
        "<system-reminder>\n"
        "Editor screen state at the START of this turn (before any tools you call now). "
        "After you call tools, rely on the tool results for what changed — describe what YOU "
        "changed, and don't say something is 'already' set if your own tool calls just set it.\n"
        f"```json\n{state_json}\n```\n"
        "</system-reminder>"
    )
    reminders = [state_reminder]
    if element_guidance:
        reminders.append(
            "<system-reminder>\n"
            "Elements attached on this tool (state_context.active_elements lists what each placed). "
            "Weave their rules into the prompt when the user asks; a prompt-only element works "
            "through the prompt's words.\n"
            f"{element_guidance}\n"
            "</system-reminder>"
        )
    if skill_guidance:
        reminders.append(
            "<system-reminder>\n"
            "Skill guidance for this tool (from the user's installed skills):\n\n"
            f"{skill_guidance}\n"
            "</system-reminder>"
        )

    configured_max_ctx = int(
        getattr(llm_config, "max_context_tokens", 128_000) or 128_000
    )
    context_key = _prompt_agent_context_key(llm_config)
    learned_cap = _PROMPT_AGENT_CONTEXT_CAPS.get(context_key)
    max_ctx = min(configured_max_ctx, learned_cap) if learned_cap else configured_max_ctx
    messages, max_tokens = _prepare_prompt_agent_request(
        conversation_history=request.conversation_history,
        system_prompt=system_prompt,
        reminders=reminders,
        tools=TOOL_SCHEMAS,
        max_context_tokens=max_ctx,
    )

    # Dev-mode diagnostic trace (see AgentStepRequest.debug). Built once, before
    # the LLM call, so it's available in every return path — success, refusal,
    # and every exception branch below — with raw_response/error_type filled in
    # as each path learns them.
    debug_info: Optional[dict] = None
    if request.debug:
        debug_info = {
            "model": llm_config.get_model(),
            "api_base": llm_config.get_api_base(),
            "messages": [dict(m) for m in messages],
            "raw_response": None,
            "error_type": None,
        }

    # Telemetry: one prompt_agent_step per request/response cycle. Identity
    # fields classify through the helpers (model_family / endpoint_class);
    # errorType domain is the shared agent error list incl. refusal.
    import time as _time
    from telemetry import get_telemetry_client
    from telemetry_props import classify_agent_error, llm_config_fields
    _step_started = _time.monotonic()
    _llm_fields = llm_config_fields(llm_config)

    def _track_step(status: str, error_type: Optional[str] = None) -> None:
        try:
            props = {
                **_llm_fields,
                "durationMs": int((_time.monotonic() - _step_started) * 1000),
                "status": status,
            }
            if error_type:
                props["errorType"] = error_type
            get_telemetry_client().track("prompt_agent_step", props, category="prompt_agent")
        except Exception:
            pass

    # On a plan that keeps conversations, the step goes on in the conversation's thread and sends
    # only what's new. When that session is gone (or holds other turns than the editor's), one
    # self-contained message takes the conversation's place: never the conversation replayed.
    import llm_threads

    thread_key, agent_thread = _agent_thread(request.session_id)
    thread = agent_thread.thread
    if not _thread_goes_on(agent_thread, llm_config, request.conversation_history):
        if any(m.get("role") in ("assistant", "tool") for m in request.conversation_history):
            messages = _summary_request(request.conversation_history, system_prompt, reminders)
            if debug_info is not None:
                debug_info["messages"] = [dict(m) for m in messages]

    try:
        with llm_correlation_context("prompt-agent"):
            try:
                async def _complete():
                    with llm_threads.using(thread):
                        return await _send()

                async def _send():
                    return await llm_completion(
                        config=llm_config,
                        messages=messages,
                        tools=TOOL_SCHEMAS,
                        max_tokens=max_tokens,
                        # Stable system/tool prefix + state on the final user message
                        # preserves vLLM prefix caching across turns.
                        cacheable=True,
                        session_id=request.session_id,
                        **agent_llm_options(enable_thinking=request.thinking),
                    )

                try:
                    try:
                        resp = await _complete()
                    except llm_threads.ThreadLost:
                        # The plan lost the conversation's session: once more, self-contained.
                        log.info("Prompt-agent: the plan's session ended; continuing in a new one")
                        messages = _summary_request(request.conversation_history, system_prompt, reminders)
                        if debug_info is not None:
                            debug_info["messages"] = [dict(m) for m in messages]
                        resp = await _complete()
                    _note_reply(agent_thread, request.conversation_history, resp.content,
                                [c.id for c in resp.tool_calls or []])
                except Exception as first_error:
                    reported_cap = _reported_provider_context_limit(first_error)
                    if not reported_cap or reported_cap >= max_ctx:
                        raise

                    # A local runtime can enforce a smaller --max-model-len than its
                    # Stimma setting advertises. Learn the supplier's explicit cap,
                    # rebuild from the original history, and retry once. Nothing is
                    # inserted before the stable prompt/tool prefix.
                    _PROMPT_AGENT_CONTEXT_CAPS[context_key] = reported_cap
                    max_ctx = reported_cap
                    messages, max_tokens = _prepare_prompt_agent_request(
                        conversation_history=request.conversation_history,
                        system_prompt=system_prompt,
                        reminders=reminders,
                        tools=TOOL_SCHEMAS,
                        max_context_tokens=max_ctx,
                    )
                    if debug_info is not None:
                        debug_info["messages"] = [dict(message) for message in messages]
                    log.warning(
                        "Prompt-agent learned a smaller provider context window; "
                        "compacted and retrying",
                        configured_context=configured_max_ctx,
                        provider_context=reported_cap,
                    )
                    resp = await _complete()
                tool_calls = [AgentToolCall(id=tc.id, name=tc.name, arguments=tc.arguments) for tc in resp.tool_calls]
                if debug_info:
                    debug_info["raw_response"] = resp.content

                # Shared refusal classifier: only the categorical label egresses.
                from refusal_detection import is_refusal
                refused = not tool_calls and is_refusal(resp.content)
                if refused:
                    _track_step("failed", error_type="refusal")
                    if debug_info:
                        debug_info["error_type"] = "refusal"
                else:
                    _track_step("completed")
                return AgentStepResponse(
                    message=resp.content or "",
                    tool_calls=tool_calls,
                    thinking=resp.thinking,
                    refused=refused,
                    debug=debug_info,
                )
            except asyncio.TimeoutError:
                log.error("Prompt-agent step timed out")
                _track_step("timeout")
                if debug_info:
                    debug_info["error_type"] = "timeout"
                    raise HTTPException(
                        status_code=504,
                        detail={"message": "The request timed out. Try again.", "debug": debug_info},
                    )
                raise HTTPException(status_code=504, detail="The request timed out. Try again.")
            except ContentFilteredError as e:
                log.warning("Prompt-agent step content-filtered")
                _track_step("failed", error_type="content_filtered")
                message = "The model declined this request (content filter). Try rephrasing."
                if debug_info:
                    debug_info["error_type"] = "content_filtered"
                    debug_info["raw_response"] = getattr(e, "upstream_message", None)
                    raise HTTPException(status_code=422, detail={"message": message, "debug": debug_info})
                raise HTTPException(status_code=422, detail=message)
            except QuotaExceededError as e:
                log.warning("Prompt-agent step quota exceeded")
                _track_step("failed", error_type="quota_exceeded")
                message = str(e) or "LLM quota exceeded. Check your plan or usage and try again."
                if debug_info:
                    debug_info["error_type"] = "quota_exceeded"
                    debug_info["raw_response"] = getattr(e, "upstream_message", None)
                    raise HTTPException(status_code=429, detail={"message": message, "debug": debug_info})
                raise HTTPException(status_code=429, detail=message)
            except LLMProviderHTTPError as e:
                _track_step("failed", error_type=classify_agent_error(e))
                raise _provider_http_exception(e) from e
            except LLMUnavailableError as e:
                # A plan that couldn't answer (limit, signed out, not installed): its typed error.
                _track_step("failed", error_type=e.code)
                raise HTTPException(status_code=e.status_code, detail={"code": e.code, "message": str(e)})
            except EntitlementError as e:
                log.warning("Prompt-agent step: no active subscription")
                _track_step("failed", error_type="subscription_required")
                message = str(e) or "No active Stimma subscription."
                if debug_info:
                    debug_info["error_type"] = "subscription_required"
                    raise HTTPException(status_code=402, detail={"code": "subscription_required", "message": message, "debug": debug_info})
                raise HTTPException(status_code=402, detail={"code": "subscription_required", "message": message})
            except Exception as e:
                log.error(
                    "Prompt-agent step error",
                    error_type=type(e).__name__,
                )
                error_type = classify_agent_error(e)
                _track_step("failed", error_type=error_type)
                if debug_info:
                    debug_info["error_type"] = error_type
                    raise HTTPException(status_code=500, detail={"message": str(e), "debug": debug_info})
                raise HTTPException(status_code=500, detail=str(e))
    finally:
        if thread_key is None:
            thread.end()   # a step with no conversation id: its thread ends with it
