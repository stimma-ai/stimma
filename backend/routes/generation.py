"""Image generation routes."""
import asyncio
import json
import os
import uuid
import shutil
from collections import OrderedDict
from weakref import WeakValueDictionary
from pathlib import Path
from typing import Any, Awaitable, Callable, List, Optional, Dict, Tuple
from datetime import datetime
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, UploadFile, File, Form
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import Asset, MediaItem, MediaLineage, GenerationJob, Tool, CachedProviderTool, WorkingDocument
from database_registry import get_database_registry
from core.dependencies import get_db_session
from core.profile_context import get_current_profile, set_current_profile
from core.logging import get_logger
from models.api_models import GenerationJobRequest, GenerationJobResponse, BatchJobRequest, BatchJobResponse, MediaBatchJobRequest
from config import get_settings
from prompts import get_prompt
from utils.websocket import ws_manager
from utils.background_tasks import generation_input_media_ids
from project_service import get_project_or_404
from llm import EntitlementError

router = APIRouter(prefix="/api/generate", tags=["generation"])
log = get_logger(__name__)


def _entitlement_http_exception(e) -> HTTPException:
    """Enhance-at-submit hit EntitlementError (llm.py) — no active Stimma
    Cloud subscription. 402 + a typed code so the frontend can classify
    without matching the message string."""
    return HTTPException(
        status_code=402,
        detail={"code": "subscription_required", "message": str(e)},
    )


# Task types whose output is audio; mirrors the prompt enhancer routing used
# by post-processing chain steps.
_AUDIO_TASK_TYPES = {"text-to-audio", "text-to-music", "text-to-speech", "audio-to-audio"}
_IMAGE_INPUT_CONTROLS = {"image_picker"}
_IMAGE_FILE_FORMATS = {"file-path", "image-file"}
_NON_INPUT_IMAGE_FIELDS = {
    "aspect_ratio",
    "height",
    "image_size",
    "megapixels",
    "resolution",
    "target_resolution",
    "width",
}
_IMAGE_INPUT_FIELD_NAMES = {
    "image",
    "images",
    "input_image",
    "input_images",
    "source_image",
    "source_images",
    "pose_image",
    "reference_image",
    "reference_images",
}


def _provider_id_for_tool(tool_id: str) -> str:
    return tool_id.split(":")[0] if ":" in tool_id else tool_id


def _model_name_for_tool(tool_id: str) -> str:
    return tool_id.split(":")[-1] if ":" in tool_id else tool_id


def _count_value(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, list):
        return sum(_count_value(item) for item in value)
    if isinstance(value, dict):
        # Set references are expanded before prompt routing. A dict here is not
        # a concrete media item for this single job.
        return 0
    if isinstance(value, str):
        return 1 if value.strip() else 0
    # A library media id (what an agent's call passes) is one concrete item too.
    if isinstance(value, int) and not isinstance(value, bool):
        return 1
    return 0


def _first_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, list):
        for item in value:
            found = _first_int(item)
            if found is not None:
                return found
    return None


def _first_slot_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, list):
        if not value:
            return None
        return _first_slot_int(value[0])
    return None


def _flag(value: Any) -> bool:
    """A boolean tool parameter, which may arrive as a bool or its string form."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value is True


def _optional_int(parameters: Dict[str, Any], name: str) -> Optional[int]:
    try:
        value = parameters.get(name)
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _field_can_carry_image_input(field: str, schema_props: Dict[str, Any]) -> bool:
    lowered = field.lower()
    if (
        field.startswith("_")
        or field.endswith("_media_id")
        or field.endswith("_media_ids")
        or lowered in _NON_INPUT_IMAGE_FIELDS
    ):
        return False
    prop = schema_props.get(field) or {}
    control = str(prop.get("x-control") or "")
    if control in _IMAGE_INPUT_CONTROLS:
        return True
    if control in {"video_picker", "video_frame_picker", "audio_picker"}:
        return False

    if lowered in _IMAGE_INPUT_FIELD_NAMES or lowered.endswith("_image") or lowered.endswith("_images"):
        fmt = str(prop.get("format") or prop.get("x-format") or "").lower()
        content_type = str(prop.get("contentMediaType") or "").lower()
        item_schema = prop.get("items") if isinstance(prop.get("items"), dict) else {}
        item_fmt = str(item_schema.get("format") or item_schema.get("x-format") or "").lower()
        item_content_type = str(item_schema.get("contentMediaType") or "").lower()
        if (
            fmt in _IMAGE_FILE_FORMATS
            or item_fmt in _IMAGE_FILE_FORMATS
            or content_type.startswith("image/")
            or item_content_type.startswith("image/")
        ):
            return True
        # Historical/local tools sometimes declare media by conventional name
        # only. Keep the fallback name-based, but not description-based.
        return True
    return False


def _prompt_input_image_count(
    parameters: Dict[str, Any],
    schema_props: Dict[str, Any],
    effective_task: str,
) -> int:
    # The enhancer's video style is task-authoritative; don't let the source
    # frame make image-to-video look like an image edit.
    if "video" in (effective_task or ""):
        return 0
    return sum(
        _count_value(value)
        for field, value in parameters.items()
        if _field_can_carry_image_input(field, schema_props)
    )


def _prompt_audio_conditioned(
    parameters: Dict[str, Any],
    schema_props: Dict[str, Any],
) -> bool:
    """True when this job feeds a DRIVING audio track into the tool.

    Schema-driven, like every other media question: any parameter the tool
    declares with an `audio_picker` control that actually carries a value. An
    input marked `x-audio-role: reference` doesn't count — a voice sample steers
    audio the tool still generates, so the prompt should still describe sound
    (STP: Media Input Formats → x-audio-role). Tools that OUTPUT audio are a
    different axis (`is_audio`) and are unaffected.
    """
    for field, value in parameters.items():
        prop = schema_props.get(field) or {}
        if str(prop.get("x-control") or "") != "audio_picker":
            continue
        if str(prop.get("x-audio-role") or "driving") != "driving":
            continue
        if _count_value(value) > 0:
            return True
    return False


def _prompt_media_id(parameters: Dict[str, Any], effective_task: str) -> Optional[int]:
    if "video" in (effective_task or ""):
        # i2v enhancement may include the start frame as visual context. Keep
        # positional media-id arrays positional: [None, end_id] must not promote
        # the end frame into the "first frame" slot.
        for key in (
            "input_media_ids",
            "input_image_media_ids",
            "input_images_media_id",
            "input_image_media_id",
            "image_media_id",
            "source_image_media_id",
        ):
            found = _first_slot_int(parameters.get(key))
            if found is not None:
                return found
        return None

    priority = (
        "input_media_ids",
        "input_image_media_ids",
        "input_images_media_id",
        "input_image_media_id",
        "image_media_id",
        "source_image_media_id",
    )
    for key in priority:
        found = _first_int(parameters.get(key))
        if found is not None:
            return found
    for key, value in parameters.items():
        # Lineage (the image a remix started from) isn't an input: the enhancer isn't shown
        # it, and a Fluent program isn't keyed on it (the editor never sends it).
        if key.startswith("inspired_by"):
            continue
        if key.endswith("_media_id") or key.endswith("_media_ids"):
            found = _first_int(value)
            if found is not None:
                return found
    return None


def _prompt_input_media_ids(parameters: Dict[str, Any]) -> List[Optional[int]]:
    """Library ids of the input images in presentation order, positional:
    a non-library input keeps its slot as None so <imageN> numbering holds."""
    raw_ids = parameters.get("input_media_ids")
    if isinstance(raw_ids, int) and not isinstance(raw_ids, bool):
        return [raw_ids]
    if not isinstance(raw_ids, list):
        return []
    return [v if isinstance(v, int) and not isinstance(v, bool) else None for v in raw_ids]


def _prompt_input_image_paths(parameters: Dict[str, Any]) -> List[Optional[str]]:
    """The file the improver is shown for each input slot, positional with
    input_media_ids; None where the library original stands in (or nothing can).
    That is the prepared file (cropped, flipped, scaled...) the tool receives in place
    of the library original, or a plain file given by path with no library id (an
    agent's on-disk input), which the improver has no other way to see. A ControlNet
    map (depth, edges) is not the picture, so those slots keep the original."""
    images = parameters.get("input_images")
    if not isinstance(images, list):
        return []
    originals = parameters.get("_original_input_paths")
    preprocessors = parameters.get("_input_preprocessors")
    if not isinstance(preprocessors, list):
        preprocessors = []
    ids = _prompt_input_media_ids(parameters)
    paths: List[Optional[str]] = []
    for index, path in enumerate(images):
        mapped = index < len(preprocessors) and bool(preprocessors[index])
        if mapped or not isinstance(path, str) or not path:
            paths.append(None)
            continue
        if isinstance(originals, list):
            original = originals[index] if index < len(originals) else None
            if path != original:
                paths.append(path)  # prepared for the tool
                continue
        has_id = index < len(ids) and ids[index] is not None
        plain_file = not has_id and os.path.isfile(path) and os.access(path, os.R_OK)
        paths.append(path if plain_file else None)
    return paths if any(paths) else []


def _prompt_h3_context(
    parameters: Dict[str, Any], effective_task: Optional[str] = None,
    audio_media_ids: frozenset = frozenset(),
) -> tuple[str, Optional[float], List[Optional[int]], bool, List[Dict[str, Any]]]:
    """Derive H3's task and its exact model-visible reference presentation."""
    input_images = parameters.get("input_images")
    image_count = _count_value(input_images)

    is_ref2va = effective_task == "reference-to-video"

    # Some providers expose named frame fields instead of Stimma's unified
    # input_images array. Respect those roles when present, including last-only.
    first_present = _count_value(parameters.get("first_frame")) > 0
    last_present = _count_value(parameters.get("last_frame")) > 0
    if is_ref2va:
        task = "ref2va"
    elif first_present or last_present:
        if first_present and last_present:
            task = "fl2va"
        elif last_present:
            task = "l2va"
        else:
            task = "i2va"
    elif image_count >= 2:
        task = "fl2va"
    elif image_count == 1:
        task = "i2va"
    else:
        task = "t2va"

    raw_ids = parameters.get("input_media_ids")
    media_ids: List[Optional[int]] = []
    if isinstance(raw_ids, list):
        limit = None if is_ref2va else 2
        for value in raw_ids[:limit]:
            media_ids.append(value if isinstance(value, int) and not isinstance(value, bool) else None)
    elif isinstance(raw_ids, int) and not isinstance(raw_ids, bool):
        media_ids = [raw_ids]

    duration: Optional[float]
    try:
        raw_duration = parameters.get("duration")
        duration = float(raw_duration) if raw_duration is not None else None
    except (TypeError, ValueError):
        duration = None
    generate_audio = parameters.get("generate_audio") is not False

    manifest: List[Dict[str, Any]] = []
    if is_ref2va:
        video_count = _count_value(parameters.get("input_videos"))
        audio_count = _count_value(parameters.get("input_audios"))
        for index in range(image_count):
            manifest.append({"label": f"Picture {index + 1}", "kind": "image", "index": index})
        # Stimma's reference-video node always presents the uploaded video's
        # extracted soundtrack immediately before the corresponding video.
        for index in range(video_count):
            manifest.append({"label": f"Audio {index + 1}", "kind": "video_audio", "index": index})
            manifest.append({"label": f"Video {index + 1}", "kind": "video", "index": index})
        for index in range(audio_count):
            manifest.append({
                "label": f"Audio {video_count + index + 1}",
                "kind": "audio",
                "index": index,
            })
    # Pinned keyframes sit on the output timeline, not in the tag list:
    # unlabeled, so they are described in words rather than tagged.
    for item in parameters.get("keyframes") or []:
        if not isinstance(item, dict):
            continue
        try:
            at = float(item.get("at") or 0.0)
            length = float(item.get("length") or 0.0)
        except (TypeError, ValueError):
            continue
        if at < 0 and duration:
            at = max(0.0, duration + at)
        if _keyframe_is_sound_only(item, audio_media_ids):
            if not length and duration:
                length = max(0.0, duration - at)
            manifest.append({"kind": "keyframe", "at": at, "length": length, "sound": True, "picture": False})
        else:
            manifest.append({
                "kind": "keyframe",
                "at": at,
                "length": length,
                "sound": bool(item.get("sound")) and length > 0,
            })
    return task, duration, media_ids, generate_audio, manifest


def _keyframe_media_id(media: Any) -> Optional[int]:
    """The library media id a keyframe names, if it names one rather than a file."""
    if isinstance(media, int) and not isinstance(media, bool):
        return media
    if isinstance(media, str) and media.strip().isdigit():
        return int(media.strip())
    return None


async def keyframe_audio_media_ids(parameters: Dict[str, Any], profile_id: Optional[str] = None) -> frozenset:
    """Library media ids among the keyframes whose media is audio, from the library's own record."""
    ids = {
        media_id for item in parameters.get("keyframes") or [] if isinstance(item, dict)
        if (media_id := _keyframe_media_id(item.get("media"))) is not None
    }
    if not ids:
        return frozenset()
    from utils.query_builder import AUDIO_FORMATS

    db = get_database_registry().get_database(profile_id or get_current_profile())
    async with db.async_session_maker() as session:
        rows = await session.execute(
            select(MediaItem.id).where(MediaItem.id.in_(ids), MediaItem.file_format.in_(AUDIO_FORMATS))
        )
        return frozenset(rows.scalars().all())


def _keyframe_is_sound_only(item: Dict[str, Any], audio_media_ids: frozenset = frozenset()) -> bool:
    """A keyframe that pins sound and no picture: audio media, or a video with `picture: false`.

    Library media is known by its recorded kind (``audio_media_ids``); a file by its type."""
    if item.get("picture") is False:
        return True
    media = item.get("media")
    media_id = _keyframe_media_id(media)
    if media_id is not None:
        return media_id in audio_media_ids
    if not isinstance(media, str):
        return False
    import mimetypes

    return (mimetypes.guess_type(media)[0] or "").startswith("audio/")


async def _retain_generation_inputs(
    session: AsyncSession, parameters: Dict[str, Any]
) -> None:
    """First use makes every referenced Asset durable before work begins."""
    media_ids = generation_input_media_ids(parameters)
    if not media_ids:
        return
    from utils.background_tasks import clear_auto_delete_for_media

    await clear_auto_delete_for_media(session, media_ids, ws_manager)


def _model_from_prompt_options(prompt_options: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(prompt_options, dict):
        return None
    auto_improve = prompt_options.get("autoImprove")
    if not isinstance(auto_improve, dict):
        return None
    model = auto_improve.get("model")
    return str(model) if isinstance(model, str) and model.strip() else None


def _prompt_pipeline_context(
    tool_id: str,
    task_type: Optional[str],
    prompt_options: Optional[Dict[str, Any]],
) -> tuple[Optional[str], Optional[str], str, Dict[str, Any]]:
    model: Optional[str] = None
    model_vendor: Optional[str] = None
    effective_task = task_type or ""
    schema_props: Dict[str, Any] = {}
    try:
        from providers.registry import ProviderRegistry
        provider_tool = ProviderRegistry.get_instance().get_tool(tool_id)
        if provider_tool:
            descriptor = provider_tool[1]
            metadata = getattr(descriptor, "metadata", None) or {}
            model = (
                getattr(descriptor, "model", None)
                or metadata.get("model_name")
                or metadata.get("model")
            )
            model_vendor = getattr(descriptor, "model_vendor", None) or metadata.get("model_vendor")
            effective_task = task_type or descriptor.task_type or ""
            schema_props = (descriptor.parameter_schema or {}).get("properties", {})
            if not model:
                model = _model_from_prompt_options(prompt_options) or getattr(descriptor, "name", None)
    except Exception as e:
        log.warning(f"Could not resolve tool descriptor for prompt pipeline ({tool_id}): {e}")
    model = model or _model_from_prompt_options(prompt_options) or _model_name_for_tool(tool_id)
    return model, model_vendor, effective_task, schema_props


def _should_consume_forever_reservation(request) -> bool:
    # New clients send true only for a reserved forever work request and false
    # for manual/local submits. Omitted is a normal, unreserved submission.
    return getattr(request, "forever_work_reserved", None) is True


async def _claim_forever_reservation(generation_queue, request, provider_id: str) -> None:
    if not _should_consume_forever_reservation(request):
        return
    reservation_id = getattr(request, "forever_reservation_id", None)
    generator_instance_id = getattr(request, "generator_instance_id", None)
    if not reservation_id or not generator_instance_id or not await generation_queue.claim_work_reservation(
        reservation_id, generator_instance_id, provider_id
    ):
        raise HTTPException(status_code=409, detail="Forever-mode work reservation is missing, expired, or already used")


def _prompt_preload_for_batch_index(request, idx: int) -> Optional[Dict[str, Any]]:
    preloads = getattr(request, "prompt_preloads", None)
    if not isinstance(preloads, list) or idx >= len(preloads):
        return None
    preload = preloads[idx]
    return preload if isinstance(preload, dict) else None


# A batch's children at once: each one's prompt work (a Fluent draw read by the chat model,
# or an enhance) is its own model call, so one after another they add up before anything queues.
_BATCH_PROMPT_CONCURRENCY = 4


def _capture_fluent_generation(
    prompt_options: Optional[Dict[str, Any]],
    profile_id: Optional[str] = None,
) -> Optional[Tuple[int, int]]:
    """Capture the tab scope's Fluent teardown generation at request entry (before any awaits)."""
    from prompt_programs import session as fluent_session

    cleaned = fluent_session.normalize_scope_key((prompt_options or {}).get("fluentScopeKey"))
    if not cleaned:
        return None
    return fluent_session.scope_generation(cleaned, profile_id=profile_id or get_current_profile())


async def _bind_submit_fluent_session(
    cleaned_scope: str,
    *,
    profile_id: str,
    project_id: Optional[int],
    initial_fluent_gen: Optional[Tuple[int, int]],
) -> str:
    """Bind the live Fluent session for a submit without reopening after teardown.

    If the tab's Fluent session ended or started tearing down after request entry
    (``initial_fluent_gen``), return a guaranteed-stale ``ended:...`` sentinel so
    the submit finishes gracefully without creating a replacement chat.
    """
    from prompt_programs import session as fluent_session

    if initial_fluent_gen is not None and (
        fluent_session.is_ending(cleaned_scope, profile_id=profile_id)
        or fluent_session.scope_generation(cleaned_scope, profile_id=profile_id) != initial_fluent_gen
    ):
        return f"ended:{initial_fluent_gen[0]}:{initial_fluent_gen[1]}"
    return await fluent_session.live_session_id(
        cleaned_scope, profile_id=profile_id, project_id=project_id, create=True,
    )


async def _batch_prompt_preflight(
    parameters: Dict[str, Any],
    request,
    *,
    initial_fluent_gen: Optional[Tuple[int, int]] = None,
) -> Optional[str]:
    """What a batch's children share, checked once before any of them: a Fluent prompt too
    long to read fails the submit before anything is queued, and a scoped batch binds one
    Fluent session ID up front so children queued behind the concurrency gate never reopen
    an ended session. Nothing here waits on a model: each child draws from whatever of its
    slots is read by then."""
    prompt = parameters.get("prompt")
    options = request.prompt_options or {}
    if not isinstance(prompt, str) or not prompt or options.get("raw"):
        return None
    from prompt_programs import session as fluent_session
    profile_id = get_current_profile()
    cleaned_scope = fluent_session.normalize_scope_key(options.get("fluentScopeKey"))
    if initial_fluent_gen is None and cleaned_scope:
        initial_fluent_gen = fluent_session.scope_generation(cleaned_scope, profile_id=profile_id)
    program_opts = options.get("program")
    slots_enabled = (
        isinstance(program_opts, dict)
        and bool(program_opts.get("enabled"))
        and prompt_enhance_context(parameters, request.tool_id, request.task_type, options)["program_supported"]
    )
    auto_improve = options.get("autoImprove") or {}
    translate_opts = options.get("translate") or {}
    wants_llm = bool(auto_improve.get("enabled")) or bool(
        translate_opts.get("enabled") and translate_opts.get("language")
    )
    bound_session_id = (
        await _bind_submit_fluent_session(
            cleaned_scope,
            profile_id=profile_id,
            project_id=request.project_id,
            initial_fluent_gen=initial_fluent_gen,
        )
        if cleaned_scope and (slots_enabled or wants_llm)
        else None
    )
    if not slots_enabled:
        return bound_session_id
    from prompt_programs.choices import modes
    read_kwargs: Dict[str, Any] = {}
    if bound_session_id:
        read_kwargs["session_id"] = bound_session_id
    await _read_slots(prompt, profile_id=profile_id, project_id=request.project_id,
                      modes=modes(program_opts.get("choices")), elements=_fluent_elements(options),
                      variety=_fluent_variety(options, program_opts),
                      scope_key=cleaned_scope, **read_kwargs)
    return bound_session_id


def _child_failure_message(e: BaseException) -> str:
    """What a failed child's job says, as the submit would have said it."""
    if isinstance(e, HTTPException):
        detail = e.detail
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("code") or e.status_code)
        return str(detail)
    return str(e) or type(e).__name__


# create(parameters, first, error): one child as a job, queued, or failed with `error`;
# `first` for the batch's first job, which carries its total. Returns (job id, failed).
_CreateChild = Callable[[Dict[str, Any], bool, Optional[str]], Awaitable[tuple[int, bool]]]


async def _submit_batch_child(queue, fields: dict, error: str | None) -> tuple[int, bool]:
    from prompt_rewrite import PromptRewriteError

    try:
        if error is None:
            return await queue.submit_batch_job(**fields), False
        return await queue.submit_failed_batch_job(**fields, error=error), True
    except PromptRewriteError as exc:
        # Siblings may have committed already. Account for this slot without
        # retrying the unsafe text, including any title on the first child.
        params = fields["parameters"]
        fields["parameters"] = {
            "_scrubbed": True,
            **{k: params[k] for k in ("_batch_index", "_batch_presentation_only") if k in params},
        }
        fields["batch_output_title"] = None
        return await queue.submit_failed_batch_job(**fields, error=str(exc)), True


async def _queue_children_as_ready(
    children: List[Dict[str, Any]],
    request,
    create: _CreateChild,
    before_first: Callable[[], Awaitable[None]],
    *,
    initial_fluent_gen: Optional[Tuple[int, int]] = None,
) -> Tuple[List[int], bool]:
    """Every child through the generate-time prompt pipeline, each queued as soon as its
    own prompt is ready (in order among those ready together), so the first image starts
    while the rest are still being written. Returns the job ids in child order, and
    whether any child failed.

    The failure rule: what every child shares (_batch_prompt_preflight) fails the submit
    before anything runs. After that a child whose prompt fails is a failed job of the
    batch, reported like any job that fails, while the others go ahead. Until one child's
    prompt has succeeded nothing is queued, and if none does (the chat model is missing or
    unreachable, say) the submit fails with the first child's error.
    `before_first` runs once, just before the first job is made."""
    if initial_fluent_gen is None:
        initial_fluent_gen = _capture_fluent_generation(request.prompt_options)
    batch_session_id: Optional[str] = None
    if children:
        batch_session_id = await _batch_prompt_preflight(
            children[0], request, initial_fluent_gen=initial_fluent_gen,
        )
    gate = asyncio.Semaphore(_BATCH_PROMPT_CONCURRENCY)

    async def one(idx: int, parameters: Dict[str, Any]) -> Dict[str, Any]:
        async with gate:
            pipeline_extra: Dict[str, Any] = {}
            if batch_session_id:
                pipeline_extra["fluent_session_id"] = batch_session_id
            if initial_fluent_gen is not None:
                pipeline_extra["initial_fluent_gen"] = initial_fluent_gen
            return await _apply_generation_prompt_pipeline(
                parameters,
                tool_id=request.tool_id,
                task_type=request.task_type,
                prompt_options=request.prompt_options,
                prompt_preload=_prompt_preload_for_batch_index(request, idx),
                generator_instance_id=request.generator_instance_id,
                project_id=request.project_id,
                **pipeline_extra,
            )

    # The batch's one tile hears which prompt step is running (prompt_stage); each child's
    # task copies the context, so they share what the tile was last told.
    from prompt_stage import for_tile
    with for_tile(getattr(request, "client_ref", None)):
        tasks = {asyncio.ensure_future(one(idx, parameters)): idx for idx, parameters in enumerate(children)}
    job_ids: List[Optional[int]] = [None] * len(children)
    held: List[Tuple[int, Exception]] = []  # failures before any child succeeded
    made = 0
    any_failed = False

    async def make(idx: int, parameters: Dict[str, Any], error: Optional[str]) -> None:
        nonlocal made, any_failed
        if made == 0:
            await before_first()
        job_ids[idx], child_failed = await create(parameters, made == 0, error)
        made += 1
        any_failed = any_failed or child_failed

    def failed(idx: int, error: Exception) -> Dict[str, Any]:
        log.warning(f"Batch child {idx}: prompt failed, reported as a failed job: {_child_failure_message(error)[:200]}")
        return children[idx]

    try:
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in sorted(done, key=tasks.__getitem__):
                idx = tasks[task]
                error = task.exception()
                if error is not None:
                    if not isinstance(error, Exception):
                        raise error
                    if made:
                        await make(idx, failed(idx, error), _child_failure_message(error))
                    else:
                        held.append((idx, error))
                    continue
                await make(idx, task.result(), None)
                for held_idx, held_error in held:
                    await make(held_idx, failed(held_idx, held_error), _child_failure_message(held_error))
                held.clear()
        if held:
            raise min(held, key=lambda h: h[0])[1]
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    return [job_id for job_id in job_ids if job_id is not None], any_failed


def _with_request_metadata(parameters: Dict[str, Any], request) -> Dict[str, Any]:
    """A batch child's parameters with the request's prompt metadata and auto markers."""
    parameters = dict(parameters)
    if request.prompt_metadata:
        parameters["prompt_metadata"] = request.prompt_metadata.model_dump()
    if request.auto_marker_ids:
        parameters["auto_marker_ids"] = request.auto_marker_ids
    return parameters


async def _settle_batch(generation_queue, batch_id: str, profile_id: Optional[str]) -> None:
    """After the response: the batch's progress counted with its failed children, closing
    it when they were the last to finish. Run after the response so a batch never closes
    before its submitter has its id."""
    if profile_id:
        set_current_profile(profile_id)
    try:
        await generation_queue.settle_batch(batch_id, profile_id)
    except Exception as e:
        log.warning(f"Batch {batch_id}: settling failed children failed: {e}")


_PROGRAM_UNSUPPORTED_MODES = ("minimax-h3", "ideogram", "ideogram-edit", "audio", "edit", "qwen-image-2.1-edit", "flux3-klein-edit", "minimax-h3-image-edit")


def prompt_enhance_context(
    parameters: Dict[str, Any],
    tool_id: str,
    task_type: Optional[str],
    prompt_options: Optional[Dict[str, Any]],
    audio_media_ids: frozenset = frozenset(),
    *,
    input_image_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Everything the enhancer needs to know about this generation, in one place:
    the model and its style, video/audio, the input images, the canvas. Used by the
    per-image enhancer and by the slots path alike. ``audio_media_ids`` names the
    keyframes' library media that is audio (``keyframe_audio_media_ids``)."""
    from model_family import model_family
    from prompt_pipeline import is_ideogram4
    from routes.prompt_enhancement import enhancement_mode

    model, model_vendor, effective_task, schema_props = _prompt_pipeline_context(tool_id, task_type, prompt_options)
    family = model_family(model)
    h3: tuple = (None, None, [], True, [])
    if family == "minimax-h3":
        h3 = _prompt_h3_context(parameters, effective_task, audio_media_ids)
    ideogram_json = is_ideogram4(model_vendor, model)
    input_media_ids: List[Optional[int]] = []
    if family in ("qwen-image-2.1", "flux-3-klein", "minimax-h3-image") or ideogram_json:
        input_media_ids = _prompt_input_media_ids(parameters)
    is_video = "video" in effective_task
    is_audio = effective_task in _AUDIO_TASK_TYPES
    if input_image_count is not None:
        resolved_image_count = 0 if is_video else max(0, int(input_image_count))
    else:
        resolved_image_count = _prompt_input_image_count(parameters, schema_props, effective_task)
    mode = enhancement_mode(family, is_video=is_video, is_image_edit=resolved_image_count > 0 and not is_video, is_audio=is_audio)
    if ideogram_json:
        # Ideogram's JSON: a caption of the whole image, or for an edit (Ideogram 4.6
        # with input images) its instruction caption.
        mode = "ideogram-edit" if resolved_image_count > 0 and not is_video else "ideogram"
    return {
        "model": model,
        "model_vendor": model_vendor,
        "effective_task": effective_task,
        "schema_props": schema_props,
        "mode": mode,
        # Structured formats (MiniMax H3's Context-IR, Ideogram JSON) are enhanced per
        # image without slots for now; so are image edits and audio, whose prompt is an
        # instruction ("remove the man on the left") or a sound, not a picture to vary.
        "program_supported": mode not in _PROGRAM_UNSUPPORTED_MODES,
        "enhance": {
            "is_video": is_video,
            "is_audio": is_audio,
            "input_image_count": resolved_image_count,
            "audio_conditioned": _prompt_audio_conditioned(parameters, schema_props),
            "media_id": _prompt_media_id(parameters, effective_task),
            "h3_task": h3[0],
            "h3_duration": h3[1],
            "h3_media_ids": h3[2],
            "h3_generate_audio": h3[3],
            "h3_reference_manifest": h3[4],
            "input_media_ids": input_media_ids,
            "input_image_paths": _prompt_input_image_paths(parameters),
            "start_frame_crop_shape": parameters.get("_start_frame_crop_shape"),
            # An Ideogram 4.6 edit is drawn on image 1's shape unless the tool is told to
            # edit at the requested width and height.
            "edit_at_resolution": _flag(parameters.get("edit_at_resolution")),
            "references_only": _flag(parameters.get("references_only")),
            "width": _optional_int(parameters, "width"),
            "height": _optional_int(parameters, "height"),
        },
    }


async def _apply_generation_prompt_pipeline(
    parameters: Dict[str, Any],
    *,
    tool_id: str,
    task_type: Optional[str],
    prompt_options: Optional[Dict[str, Any]],
    prompt_preload: Optional[Dict[str, Any]],
    generator_instance_id: Optional[str] = None,
    project_id: Optional[int] = None,
    forever: bool = False,
    improve_outcome: Optional[Dict[str, Any]] = None,
    fluent_session_id: Optional[str] = None,
    initial_fluent_gen: Optional[Tuple[int, int]] = None,
) -> Dict[str, Any]:
    """`improve_outcome`, when passed, receives what classic Improve did (see
    run_prompt_pipeline's `outcome`), e.g. a fallback to the prompt as given."""
    prompt = parameters.get("prompt")
    if not isinstance(prompt, str):
        return parameters

    profile_id = get_current_profile()
    if initial_fluent_gen is None:
        initial_fluent_gen = _capture_fluent_generation(prompt_options, profile_id)

    from prompt_pipeline import run_prompt_pipeline

    from prompt_programs import session as fluent_session
    fluent_scope_key = fluent_session.normalize_scope_key((prompt_options or {}).get("fluentScopeKey"))

    # A client-supplied preload wins if present (manual/legacy submits). Forever
    # mode no longer sends one - it registers intent via the prompt warm pool
    # instead, so fall back to whatever the server has kept warm for this
    # generator instance. Either way, a miss just means the synchronous
    # enhance-at-submit path below runs, exactly like today with no preload.
    # A preload never saw a scoped Fluent session (same rule as run_prompt_pipeline).
    effective_preload = None if fluent_scope_key else prompt_preload
    if effective_preload is None and generator_instance_id and not fluent_scope_key:
        from generation_queue import get_generation_queue
        try:
            effective_preload = get_generation_queue().consume_prompt_warm_pool(generator_instance_id)
        except Exception as e:
            # A miss must never regress a submit - if the warm pool itself is
            # broken, fall through to the synchronous enhance-at-submit path
            # exactly as if no preload existed, same as a normal cache miss.
            log.warning(f"Prompt warm pool consume failed for {generator_instance_id}: {e}")
            effective_preload = None

    db = get_database_registry().get_database(profile_id)
    ctx = prompt_enhance_context(parameters, tool_id, task_type, prompt_options,
                                 await keyframe_audio_media_ids(parameters, profile_id))
    model, model_vendor = ctx["model"], ctx["model_vendor"]
    from lora_notes import lora_context_for, prepend_missing_triggers
    raw = bool((prompt_options or {}).get("raw"))
    # The prompt menu's LoRA choices. Absent (older clients, the agent, builds without
    # Fluent) means the classic behavior: the enhancer is told triggers and notes, and
    # nothing is added after. Fluent builds send both explicitly.
    lora_choice = (prompt_options or {}).get("loraTriggers")
    lora_triggers = lora_choice is not False
    add_triggers = lora_choice is True
    lora_notes = (prompt_options or {}).get("loraNotes") is not False
    auto_improve = (prompt_options or {}).get("autoImprove") or {}
    enhance_on = not raw and bool(auto_improve.get("enabled"))
    program_run = None
    level: Optional[str] = None
    fixed_spans: Optional[List[Tuple[int, int, str]]] = None
    outcome: Dict[str, Any] = improve_outcome if improve_outcome is not None else {}
    program_opts = (prompt_options or {}).get("program")
    fluent = not raw and isinstance(program_opts, dict) and bool(program_opts.get("enabled")) and ctx["program_supported"]
    if fluent:
        # Fluent: the prompt's slots and lists are drawn for this image (none: it goes as
        # written), then the per-image improver writes it for the model at the Detail
        # level, keeping every drawn value exactly. Its level (Increase Detail) is Enhance's
        # setting: off is Off, "fill" Medium, anything else on High.
        level = ("fill" if auto_improve.get("level") == "fill" else "expand") if enhance_on else "off"
        prompt_options = {**(prompt_options or {}), "autoImprove": {**auto_improve, "enabled": True, "level": level}}
        enhance_on = True
        outcome = {}
        # A preload was improved without seeing this image's draws: never used for Fluent.
        effective_preload = None
    # Direct with Increase Detail: the prompt filled as Direct fills it (lists and saved
    # wildcards drawn, slots as their words), then improved per image at that level for
    # this tool's kind of prompt (a picture, an edit, a sound, MiniMax H3), keeping every
    # drawn value and following its comments. Off sends it as filled, and so does
    # Ideogram 4, whose JSON is converted rather than written at a level (the same test
    # as run_prompt_pipeline's JSON path, and the menu's).
    direct = not raw and not fluent and bool((prompt_options or {}).get("direct"))
    from prompt_pipeline import is_ideogram4
    ideogram_json = auto_improve.get("mode") == "ideogram-json" or is_ideogram4(model_vendor, model)
    direct_improve = direct and enhance_on and not ideogram_json
    if direct and not direct_improve and enhance_on:
        prompt_options = {**(prompt_options or {}), "autoImprove": {**auto_improve, "enabled": False}}
        enhance_on = False
    if direct_improve:
        level = "fill" if auto_improve.get("level") == "fill" else "expand"
        prompt_options = {**(prompt_options or {}), "autoImprove": {**auto_improve, "enabled": True, "level": level}}
        outcome = {}
        # A preload or warm prompt was improved the classic way, without these draws.
        effective_preload = None
    lora_context = (_shape_lora_context(await lora_context_for(tool_id, parameters, profile_id), lora_triggers, lora_notes)
                    if enhance_on else None)
    # An edit's input images are either being changed or references for a new picture.
    # That is the user's intent: asked once, about the prompt as typed (before any draw
    # or fill), and handed to every improve this submit makes.
    from routes.prompt_enhancement import _EDIT_MODES
    needs_roles = enhance_on and level != "off" and ctx["mode"] in _EDIT_MODES and not ideogram_json
    translate_opts = (prompt_options or {}).get("translate") or {}
    wants_translate = (
        not raw
        and bool(translate_opts.get("enabled") and translate_opts.get("language"))
        and ctx["enhance"].get("h3_task") is None
    )
    needs_pipeline_llm = (
        (
            enhance_on
            and not ideogram_json
            and effective_preload is None
            and (level != "off" or ctx["enhance"].get("h3_task") is not None or ctx["mode"] == "minimax-h3")
        )
        or wants_translate
        or (enhance_on and ideogram_json)
    )
    submit_session_id: Optional[str] = fluent_session_id if fluent_scope_key else None
    if fluent_scope_key and not submit_session_id and (needs_roles or fluent or needs_pipeline_llm):
        submit_session_id = await _bind_submit_fluent_session(
            fluent_scope_key,
            profile_id=profile_id,
            project_id=project_id,
            initial_fluent_gen=initial_fluent_gen,
        )
    input_roles = None
    if needs_roles:
        from input_roles import roles_for_submit, to_json
        role_kwargs: Dict[str, Any] = {}
        if submit_session_id:
            role_kwargs["session_id"] = submit_session_id
        input_roles = to_json(await roles_for_submit(
            prompt=parameters["prompt"], instructions=(auto_improve.get("instructions") or "").strip() or None,
            count=ctx["enhance"].get("input_image_count", 0), project_id=project_id,
            scope_key=fluent_scope_key, profile_id=profile_id, **role_kwargs))
    # The elements attached on the tool (elements/resolver.py): what Enhance and Fluent's
    # per-image writer must keep. Enhance off sends the prompt as typed; the elements'
    # references and LoRAs are already in the parameters either way.
    element_context = _element_context(prompt_options, fluent) if enhance_on else None
    if element_context:
        # Validate before the pipeline can fall back to an unenhanced prompt.
        from elements.resolver import element_guidance_text
        element_guidance_text(element_context)
    pipeline = dict(
        prompt_options=prompt_options,
        model=model,
        model_vendor=model_vendor,
        lora_context=lora_context,
        element_context=element_context,
        **ctx["enhance"],
        profile_id=profile_id,
        project_id=project_id,
        level=level,
        input_roles=input_roles,
    )
    if submit_session_id:
        pipeline["session_id"] = submit_session_id
    ahead: Dict[str, Any] = {}
    if fluent:
        # Generate forever: the pool's draws come improved ahead, under a signature of
        # everything the improved text depends on.
        improve_ahead = None
        if forever and generator_instance_id:
            improve_ahead = {"signature": await improve_signature(pipeline, ctx["mode"]), "pipeline": pipeline}
        slot_kwargs: Dict[str, Any] = {}
        if submit_session_id:
            slot_kwargs["session_id"] = submit_session_id
        program_run, prompt, fixed_spans = await _run_slots(
            prompt, program_opts, project_id=project_id, profile_id=profile_id,
            hot_draws_for=generator_instance_id if forever else None,
            improve_ahead=improve_ahead, ahead=ahead,
            elements=_fluent_elements(prompt_options),
            variety=_fluent_variety(prompt_options, program_opts),
            scope_key=fluent_scope_key,
            **slot_kwargs,
        )
    filled: Optional[str] = None
    if direct_improve:
        direct_session_live = True
        if fluent_scope_key and submit_session_id:
            direct_session_live = await fluent_session.is_session_live(
                fluent_scope_key, submit_session_id, profile_id=profile_id
            )
        improve_ahead = None
        if forever and generator_instance_id and direct_session_live:
            improve_ahead = {"signature": await improve_signature(pipeline, ctx["mode"]), "pipeline": pipeline}
            if fluent_scope_key and submit_session_id:
                direct_session_live = await fluent_session.is_session_live(
                    fluent_scope_key, submit_session_id, profile_id=profile_id
                )
                if not direct_session_live:
                    improve_ahead = None
        prompt, fixed_spans = _direct_fill(prompt, profile_id=profile_id, project_id=project_id,
                                           hot_fills_for=generator_instance_id if (forever and direct_session_live) else None,
                                           improve_ahead=improve_ahead, ahead=ahead)
        filled = prompt
    settings = {k: v for k, v in pipeline.items() if k != "prompt_options"}
    if ahead and fluent_scope_key and submit_session_id:
        if not await fluent_session.is_session_live(
            fluent_scope_key, submit_session_id, profile_id=profile_id
        ):
            ahead.clear()
    if ahead:
        log.info("[prompt-program] hot draw, improved ahead: no model call at submit")
        processed_prompt = ahead["sent"]
        outcome = ahead["improve"]
    else:
        # An improver that fails sends the prompt as filled (run_prompt_pipeline), in
        # Fluent and Direct alike.
        processed_prompt = await run_prompt_pipeline(
            db,
            prompt,
            prompt_options,
            prompt_preload=effective_preload,
            fixed_spans=fixed_spans,
            outcome=outcome,
            **settings,
        )

    updated = dict(parameters)
    updated["prompt"] = processed_prompt
    if program_run is not None:
        # What the image was made from, stored with it: the draws, the choices, the prompt
        # sent and what the improver did.
        updated["prompt_program"] = {**program_run, "level": level, "sent": processed_prompt,
                                     "improve": outcome or {}}
    elif filled is not None or (fluent and level != "off"):
        # Direct, improved (or Fluent improved with nothing to draw, its prompt as written):
        # the prompt as filled, its Detail level, what was sent and what the improver did.
        updated["prompt_direct"] = {"filled": filled if filled is not None else prompt, "level": level,
                                    "sent": processed_prompt, "improve": outcome or {}}
    # Trigger words for every LoRA this run uses, at the front when missing (Fluent and
    # Direct; never Raw, and never inside a structured format). Only when no model wrote
    # the prompt: the improver works them in itself, a phrase in its own words.
    # An Ideogram JSON caption reused with Enhance off is structured too: a trigger word in
    # front of it would make it invalid JSON.
    from routes.prompt_enhancement import _looks_like_ideogram_json
    ideogram_mode = ctx["mode"] in ("ideogram", "ideogram-edit")
    reused_caption = isinstance(updated.get("prompt"), str) and _looks_like_ideogram_json(updated["prompt"])
    structured = ctx["mode"] == "minimax-h3" or (ideogram_mode and (enhance_on or reused_caption))
    model_wrote = (outcome or {}).get("improved") == "true"
    if not raw and add_triggers and not structured and not model_wrote and isinstance(updated.get("prompt"), str):
        updated["prompt"] = prepend_missing_triggers(updated["prompt"], await lora_context_for(tool_id, updated, profile_id))
    return updated


async def _remix_elements(db: AsyncSession, media_id: int) -> List[Dict[str, Any]]:
    """The elements a library item was made with, for Remix. Never fails a remix."""
    from elements.lineage import remix_elements
    try:
        return await remix_elements(db, media_id)
    except Exception as exc:
        log.warning(f"[elements] No element lineage for media {media_id}: {exc}")
        return []


def _fluent_elements(prompt_options: Optional[Dict[str, Any]]) -> str:
    """What the run's attached elements fix, as Fluent's variant writer is told it."""
    from elements.resolver import fluent_element_text
    return fluent_element_text((prompt_options or {}).get("elementContext"))


def _fluent_variety(prompt_options: Optional[Dict[str, Any]],
                    program_opts: Optional[Dict[str, Any]] = None) -> Optional[float]:
    """Continuous 0.0-1.0 Fluent variety value from program options or prompt options, or None for default."""
    from prompt_programs.variants import clamp_variety
    raw = (program_opts or {}).get("variety") if isinstance(program_opts, dict) else None
    if raw is None and isinstance(prompt_options, dict):
        raw = prompt_options.get("variety")
    if raw is None:
        return None
    return clamp_variety(raw)


def _element_context(prompt_options: Optional[Dict[str, Any]], fluent: bool) -> Optional[Dict[str, Any]]:
    """The run's element context, with each element's instructions as written for this writer."""
    context = (prompt_options or {}).get("elementContext")
    if not isinstance(context, dict) or not (context.get("elements") or context.get("guidance")):
        return None
    if not fluent:
        return context
    elements = []
    for e in context.get("elements") or []:
        if isinstance(e, dict) and isinstance(e.get("instructions"), dict):
            texts = e["instructions"]
            e = {**e, "instructions": {**texts, "enhance": texts.get("fluent") or texts.get("enhance") or ""}}
        elements.append(e)
    return {**context, "elements": elements}


def _shape_lora_context(context: Optional[List[Dict[str, Any]]], triggers: bool, notes: bool) -> Optional[List[Dict[str, Any]]]:
    """What the model is told about the LoRAs, per the prompt menu's choices."""
    if not context:
        return context
    return [{**c, "trigger_words": c.get("trigger_words") if triggers else [], "notes": c.get("notes") if notes else ""}
            for c in context]


def _slots_failed(e: Exception) -> HTTPException:
    """A Fluent run that can't start: 424 when the chat model or its reading of the slots
    is unusable, 422 for the program itself."""
    from llm_resolver import LLMUnavailableError
    from prompt_programs.reader import ReaderFailed

    status, code = (424, getattr(e, "code", "llm_unavailable")) if isinstance(e, (ReaderFailed, LLMUnavailableError)) \
        else (422, getattr(e, "code", "program_failed"))
    # Said in the log too: a run that can't start is otherwise only a bare status there.
    log.info(f"[prompt-program] run not started ({code}): {str(e)[:200]}")
    return HTTPException(status_code=status, detail={"code": code, "message": f"Generation was not started: {e}"})


async def _read_slots(prompt: str, *, profile_id: Optional[str], project_id: Optional[int],
                      modes: Optional[Dict[str, str]] = None, elements: str = "",
                      variety: Optional[float] = None,
                      scope_key: Optional[str] = None,
                      session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The prompt's slots as they stand now (prompt_programs.slots.current): never waits on the
    slot reader or narrowing, and starts reading whatever isn't read yet for later images. Only
    a prompt too long to read fails, as _slots_failed. `modes`: the slots the user chose to flesh
    out or vary (prompt_programs.choices.modes)."""
    from prompt_programs import slots
    from prompt_programs.program import ProgramError

    extra: Dict[str, Any] = {}
    if session_id:
        extra["session_id"] = session_id
    try:
        return await slots.current(prompt, profile_id=profile_id, project_id=project_id, modes=modes, elements=elements,
                                   variety=variety, scope_key=scope_key, **extra)
    except ProgramError as e:
        raise _slots_failed(e) from None


async def _run_slots(
    prompt: str,
    program_opts: Dict[str, Any],
    *,
    project_id: Optional[int],
    profile_id: Optional[str],
    hot_draws_for: Optional[str] = None,
    improve_ahead: Optional[Dict[str, Any]] = None,
    ahead: Optional[Dict[str, Any]] = None,
    elements: str = "",
    variety: Optional[float] = None,
    scope_key: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], str, Optional[List[Tuple[int, int, str]]]]:
    """One image's draw of its prompt's slots and lists: (the record stored with the image,
    the filled prompt, where each drawn value stands in it). The filled prompt is the
    user's text with the slots and lists drawn, its comment lines and [exact text] still in
    place, for the improver. A prompt with nothing that varies has no program: (None, the
    prompt as written, None). The slots can't be read (the chat model unreachable, or its
    reading unusable): a 424, and nothing is generated. `hot_draws_for`: a forever-mode
    submit's generator instance, served a draw its pool made ahead when one is current.
    `improve_ahead` ({"signature", "pipeline"}: improve_signature and the run_prompt_pipeline
    arguments) has the pool improve its draws too; a draw served improved fills `ahead`
    with the prompt to send ("sent") and what the improver did ("improve")."""
    from llm_resolver import LLMUnavailableError
    from prompt_programs.choices import expand, kept, modes
    from prompt_programs.fix import await_judge, prompt_view, realize_and_fix
    from prompt_programs.fluent import attach_writer, count_draw
    from prompt_programs.program import ProgramError, draw_seed, model_failure, spans_of

    choices = dict(program_opts.get("choices") or {})
    eff_variety = variety if variety is not None else program_opts.get("variety")
    read_extra: Dict[str, Any] = {}
    if session_id:
        read_extra["session_id"] = session_id
    entry = await _read_slots(prompt, profile_id=profile_id, project_id=project_id, modes=modes(choices),
                              elements=elements, variety=eff_variety, scope_key=scope_key, **read_extra)
    if not entry or not entry.get("key"):
        return None, prompt, None
    attach_writer(entry, profile_id)
    # An agent's keep_choices: the same holds as choices of values, named as its results name them.
    if program_opts.get("keep_choices"):
        choices.update(kept(entry, program_opts["keep_choices"]))
    pins, edits, chosen = expand(entry, choices)
    fixed = program_opts.get("fixed") or None
    # An explicit draw seed repeats what that seed drew for this prompt before (agent `draw_seed`):
    # the slots' least-used draws move with every image, so each draw's texts are remembered by its
    # seed, not recomputed.
    seeded = program_opts.get("draw_seed") is not None
    seed = draw_seed(program_opts.get("draw_seed"))
    replay_key = entry.get("replay_key") or entry["key"]
    from prompt_programs.fluent import _store
    store = _store(profile_id)
    if store is not None and seeded:
        try:
            fixed = {**store.seeded(replay_key, seed), **(fixed or {})} or None
        except ValueError:
            pass
    try:
        # The tile says so while this image's details are picked (prompt_stage).
        from prompt_stage import say
        await say("picking")
        # The judge is how the draws fit together: wait for it before a hot draw is taken,
        # so the pool's signature sees it ready.
        await await_judge(entry, project_id=project_id)
        hot = None
        if hot_draws_for and program_opts.get("draw_seed") is None and not fixed:
            warm_live = True
            if scope_key and session_id:
                from prompt_programs import session as fluent_session
                warm_live = await fluent_session.is_session_live(
                    scope_key, session_id, profile_id=profile_id
                )
            if warm_live:
                hot = _take_hot_draw(hot_draws_for, entry, pins=pins, edits=edits, chosen=chosen,
                                     profile_id=profile_id, project_id=project_id, improve_ahead=improve_ahead,
                                     variety=eff_variety)
        if hot is not None:
            result, fix = hot["result"], hot["fix"]
            if ahead is not None and isinstance(hot.get("sent"), str):
                ahead.update(sent=hot["sent"], improve=hot.get("improve") or {})
        else:
            # In a thread: a judge on CPU must not hold up the event loop.
            result, fix = await asyncio.to_thread(
                realize_and_fix, entry, seed=seed, pins=pins,
                fixed=fixed, edits=edits, chosen=chosen, profile_id=profile_id, project_id=project_id,
                variety=eff_variety)
            # A shipped draw counts toward its pools, with the variants the judge refused on the way
            # (a hot draw was counted when its buffer drew it).
            count_draw(entry, result, profile_id=profile_id, project_id=project_id, chosen=chosen, fix=fix)
            if store is not None:
                slots_of = {s["id"] for s in entry.get("slots") or []} | {p["id"] for p in entry.get("picks") or []}
                try:
                    store.remember(replay_key, seed, {d.id: str(d.value) for d in result.draws
                                                      if d.id in slots_of and d.value is not None})
                except (OSError, ValueError) as e:
                    log.warning(f"[prompt-program] remembering draw seed {seed} failed: {e}")
    except Exception as e:
        failure = e if isinstance(e, (ProgramError, LLMUnavailableError)) else model_failure(e)
        if failure is None:
            raise
        raise _slots_failed(failure) from None
    spans = spans_of(result)
    record = {"key": entry["key"], "replay_key": entry.get("replay_key") or entry["key"],
              "version": entry.get("version"), **result.to_dict(),
              "choices": choices, "filled": result.prompt, "spans": [list(s) for s in spans]}
    if fix is not None:
        record["fix"] = fix
    if not (fix or {}).get("rounds"):  # the fix record's rounds carry each roll's prompt
        record["view"] = prompt_view(result)
    return record, result.prompt, spans


def _direct_fill(
    prompt: str,
    *,
    profile_id: Optional[str],
    project_id: Optional[int],
    hot_fills_for: Optional[str] = None,
    improve_ahead: Optional[Dict[str, Any]] = None,
    ahead: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[Tuple[int, int]]]:
    """One image's Direct fill for the improver (prompt_pipeline.draw_marked): the filled
    prompt and where each drawn value stands in it. `hot_fills_for`: a forever-mode
    submit's generator instance, served a fill its pool made, and improved, ahead (the
    same pool as Fluent's hot draws); a fill served improved fills `ahead` with the prompt
    to send ("sent") and what the improver did ("improve")."""
    from prompt_pipeline import _profile_wildcards_and_segments, draw_marked

    if hot_fills_for and improve_ahead:
        hot = _take_hot_fill(hot_fills_for, prompt, profile_id=profile_id, project_id=project_id,
                             improve_ahead=improve_ahead)
        if hot is not None:
            if ahead is not None and isinstance(hot.get("sent"), str):
                ahead.update(sent=hot["sent"], improve=hot.get("improve") or {})
            return hot["filled"], [tuple(s) for s in hot["spans"]]
    return draw_marked(prompt, *_profile_wildcards_and_segments(profile_id))


def _take_hot_fill(generator_instance_id: str, prompt: str, *, profile_id: Optional[str],
                   project_id: Optional[int], improve_ahead: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A current improved-ahead Direct fill for this forever submit, or None to fill
    inline. Its signature is the prompt and everything the improved text depends on
    (improve_signature, which covers the wildcards and segments it draws from), so it
    never matches a Fluent draw's. A broken pool never costs the submit."""
    import copy
    import hashlib
    from generation_queue import get_generation_queue
    try:
        signature = hashlib.sha256(json.dumps(
            {"direct": prompt, "profile_id": profile_id, "project_id": project_id,
             "improve": improve_ahead["signature"]}, sort_keys=True).encode()).hexdigest()

        def spec() -> Dict[str, Any]:
            return copy.deepcopy({"direct": prompt, "profile_id": profile_id, "project_id": project_id,
                                  "improve": improve_ahead["pipeline"]})
        return get_generation_queue().take_fluent_draw(generator_instance_id, signature, spec)
    except Exception as e:
        log.warning(f"Direct hot fills: take failed for {generator_instance_id}: {e}")
        return None


def hot_draw_signature(entry: Dict[str, Any], *, pins: Dict[str, Any], edits: Dict[str, Any],
                       chosen: Dict[str, Any], profile_id: Optional[str], project_id: Optional[int],
                       improve: Optional[str] = None, variety: Optional[float] = None) -> str:
    """Everything a Fluent draw is made from: the prepared program as committed, the
    pins, edits and slot choices the choices expand to, the profile and project, the continuous
    variety draw setting, and the Fluent settings (judges, cut, rounds, knobs); and, for a pool
    that improves its draws ahead, everything the improved text depends on (`improve`, from
    improve_signature). A hot draw is served only to a submit with the same signature."""
    import dataclasses
    import hashlib
    from prompt_programs.fix import judge_identity
    from prompt_programs.judge import settings
    from prompt_programs.variants import clamp_variety

    cfg = settings()
    payload = {
        # (whether background reading is running says nothing about what is drawn)
        "entry": {k: v for k, v in entry.items() if k not in ("working", "reading")},
        "pins": pins or {}, "edits": edits or {},
        "chosen": {k: [c.to_dict(), list(c.add)] for k, c in sorted((chosen or {}).items())},
        "profile_id": profile_id, "project_id": project_id, "settings": dataclasses.asdict(cfg),
        "variety": round(clamp_variety(entry.get("variety") if variety is None else variety), 4),
        # the judge's version and readiness: draws made before it was ready
        # aren't served once it's ready, and a new judge version never serves old draws
        "judge": judge_identity(cfg, project_id),
        "improve": improve,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


async def improve_signature(pipeline: Dict[str, Any], mode: str) -> str:
    """Everything the per-image improver's text depends on, besides the draw itself:
    the prompt options (Detail level, instructions, translation, LoRA choices), the image
    model, its family and mode, the guide text for that mode and level, the length target,
    the generation's own context (canvas, video/audio, input images), the LoRAs as the
    improver is told them, the profile's wildcards and segments, and the chat model that
    writes it. `pipeline` is the run_prompt_pipeline arguments."""
    import hashlib
    from model_family import model_family
    from prompt_pipeline import _profile_wildcards_and_segments, prompt_sources_signature
    from prompt_programs.program import model_fingerprint
    from prompt_programs.vocab import vocabulary
    from routes.prompt_enhancement import IMPROVE_VERSION, guide_template, length_target

    options = {k: v for k, v in (pipeline.get("prompt_options") or {}).items() if k not in ("program", "variety")}
    level = pipeline.get("level")
    family = model_family(pipeline.get("model"))
    guides = [guide_template(mode, fill=level == "off")]
    if pipeline.get("media_id") is not None and mode in _IMAGE_LED_GUIDES:
        guides.append(get_prompt("prompt_enhancement", _IMAGE_LED_GUIDES[mode]) or "")
    project_id = pipeline.get("project_id")
    payload = {
        "options": options,
        "level": level,
        "model": pipeline.get("model"),
        "model_vendor": pipeline.get("model_vendor"),
        "family": family,
        "mode": mode,
        "version": IMPROVE_VERSION,
        "guide": hashlib.sha256("\n\0".join(guides).encode()).hexdigest(),
        # what Improve is told of each kind of marked value (vocab/kinds/*.json)
        "kinds": [list(k.improve) for k in vocabulary().ordered_kinds()],
        "target": length_target(mode, level, family),
        "context": {k: v for k, v in pipeline.items()
                    if k not in ("prompt_options", "lora_context", "model", "model_vendor", "level")},
        "lora": pipeline.get("lora_context"),
        "sources": prompt_sources_signature(*_profile_wildcards_and_segments(pipeline.get("profile_id"))),
        "writer": await model_fingerprint(project_id),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


# The guides a video mode switches to when it is shown the source frame (style_guide).
_IMAGE_LED_GUIDES = {
    "cinematography": "improve_cinematography_image_system_prompt",
    "ltx-2.5": "improve_ltx_25_image_system_prompt",
}


def _take_hot_draw(generator_instance_id: str, entry: Dict[str, Any], *, pins: Dict[str, Any],
                   edits: Dict[str, Any], chosen: Dict[str, Any], profile_id: Optional[str],
                   project_id: Optional[int], improve_ahead: Optional[Dict[str, Any]] = None,
                   variety: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """A current hot draw for this forever submit, or None to draw inline. With
    `improve_ahead` the pool improves each draw as well (an entry then has "sent" and
    "improve"). A broken pool never costs the submit."""
    import copy
    from generation_queue import get_generation_queue
    try:
        signature = hot_draw_signature(entry, pins=pins, edits=edits, chosen=chosen, profile_id=profile_id,
                                       project_id=project_id,
                                       improve=(improve_ahead or {}).get("signature"),
                                       variety=variety)

        def spec() -> Dict[str, Any]:  # a copy the pool keeps while this signature is current
            return copy.deepcopy({"entry": entry, "pins": pins, "edits": edits, "chosen": chosen,
                                  "profile_id": profile_id, "project_id": project_id,
                                  "improve": (improve_ahead or {}).get("pipeline"),
                                  "variety": variety})
        return get_generation_queue().take_fluent_draw(generator_instance_id, signature, spec)
    except Exception as e:
        log.warning(f"Fluent hot draws: take failed for {generator_instance_id}: {e}")
        return None


# Models for which agent tool calls use model-aware enhancement by default.
# Whether their input format is required is described separately in prompt_formats.
_NATIVE_PROMPT_FORMAT_LABELS = {
    "qwen-image-2.1": "Qwen-Image-2.1",
    "flux3-klein": "FLUX.3 Klein",
    "minimax-h3": "MiniMax H3",
    "minimax-h3-image": "MiniMax H3 Image",
    "ltx-2.5": "LTX-2.5",
}


def native_prompt_format(tool_id: str, task_type: Optional[str] = None) -> Optional[str]:
    """Name of the tool's model-specific prompt format, or None for plain prose."""
    from model_family import model_family
    from prompt_pipeline import is_ideogram4, is_ideogram46
    from routes.prompt_enhancement import enhancement_mode

    model, model_vendor, effective_task, _ = _prompt_pipeline_context(tool_id, task_type, None)
    if is_ideogram46(model_vendor, model):
        return "Ideogram 4.6"
    if is_ideogram4(model_vendor, model):
        return "Ideogram 4"
    mode = enhancement_mode(
        model_family(model),
        is_video="video" in effective_task,
        is_audio=effective_task in _AUDIO_TASK_TYPES,
    )
    return _NATIVE_PROMPT_FORMAT_LABELS.get(mode.removesuffix("-edit"))


def can_vary_prompt(tool_id: str, task_type: Optional[str] = None) -> bool:
    """Whether the tool's prompt can be drawn from per image (<slots>, {a|b}): the same
    test each call makes with its real inputs, made here with the task's usual ones."""
    from model_family import model_family
    from prompt_pipeline import is_ideogram4
    from routes.prompt_enhancement import enhancement_mode

    model, model_vendor, effective_task, _ = _prompt_pipeline_context(tool_id, task_type, None)
    if is_ideogram4(model_vendor, model):
        return False
    is_video = "video" in effective_task
    mode = enhancement_mode(
        model_family(model),
        is_video=is_video,
        is_image_edit=not is_video and effective_task != "text-to-image",
        is_audio=effective_task in _AUDIO_TASK_TYPES,
    )
    return mode not in _PROGRAM_UNSUPPORTED_MODES


async def enhance_tool_prompt(
    parameters: Dict[str, Any],
    *,
    tool_id: str,
    task_type: Optional[str],
    project_id: Optional[int] = None,
    outcome: Optional[Dict[str, Any]] = None,
    literal: bool = False,
) -> Dict[str, Any]:
    """Run a submit's prompt through ToolView's Enhance pipeline, exactly as an
    editor submit with Enhance on would (same live-parameter context). `outcome`
    receives what the improver did ("fallback" plus a reason when its rewrite
    couldn't be used and the prompt went as given). `literal`: the prompt wasn't
    written in the prompt box, so nothing in it is read as its syntax."""
    return await _apply_generation_prompt_pipeline(
        parameters,
        tool_id=tool_id,
        task_type=task_type,
        prompt_options={"autoImprove": {"enabled": True}, **({"literal": True} if literal else {})},
        prompt_preload=None,
        project_id=project_id,
        improve_outcome=outcome,
    )


async def _reject_missing_project(session, request, generation_queue, provider_id) -> None:
    """Submits into a missing or deleted project fail before anything queues."""
    project_id = getattr(request, "project_id", None)
    if project_id is None:
        return
    from project_service import is_live_project

    if await is_live_project(session, project_id):
        return
    await _decline_unqueued_reserved_work(generation_queue, request, provider_id, False)
    raise HTTPException(status_code=404, detail="Project not found")


async def _decline_unqueued_reserved_work(
    generation_queue,
    request,
    provider_id: Optional[str],
    reservation_handed_to_queue: bool,
) -> None:
    if reservation_handed_to_queue or not _should_consume_forever_reservation(request):
        return
    if not request.generator_instance_id or not provider_id:
        return
    try:
        reservation_id = getattr(request, "forever_reservation_id", None)
        if reservation_id:
            await generation_queue.decline_work_reservation(
                reservation_id, request.generator_instance_id, provider_id
            )
        else:
            await generation_queue.decline_work_request(request.generator_instance_id, provider_id)
    except Exception as e:
        log.warning(
            "Failed to decline reserved forever work after pre-queue submit failure: "
            f"generator_instance_id={request.generator_instance_id}, backend={provider_id}: {e}"
        )


# NOTE: Legacy endpoints removed:
# - /tasks - use /api/tools/providers/tools instead
# - /generators - use /api/tools/providers instead
# - /loras/refresh - use /api/tools/refresh instead


@router.get("/folder")
async def get_generation_folder(
    project_id: Optional[int] = Query(None),
    session: AsyncSession = Depends(get_db_session),
):
    """Compatibility endpoint returning server-owned generation staging."""
    import app_dirs

    profile_id = get_current_profile()
    if project_id is not None:
        await get_project_or_404(session, project_id)
    folder = app_dirs.get_managed_staging_dir(profile_id, "generated")
    folder.mkdir(parents=True, exist_ok=True)
    return {"path": str(folder)}


@router.post("/upload-reference")
async def upload_reference_image(
    file: UploadFile = File(...),
    materialize_asset: bool = Form(True),
    project_id: Optional[int] = Form(None),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Upload a reference image for image-to-image tasks.

    The image is uploaded directly into the library with a database record,
    so it won't be lost if referenced in generation data.

    Returns the path and metadata of the uploaded file.
    """
    from upload_service import get_upload_service, UploadError

    if project_id is not None:
        await get_project_or_404(session, project_id)

    try:
        upload_service = get_upload_service()
        content = await file.read()
        media_item, file_path = await upload_service.upload_file(
            content,
            file.filename or "upload.png",
            project_id=project_id,
            materialize_asset=materialize_asset,
        )

        return {
            "path": file_path,
            "filename": Path(file_path).name,
            "media_id": media_item.id,
            "file_hash": media_item.file_hash,
            "width": media_item.width,
            "height": media_item.height,
        }
    except UploadError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error(f"Failed to upload reference image: {e}")
        raise HTTPException(status_code=500, detail="Failed to upload file")


@router.delete("/upload-reference/{filename}")
async def delete_reference_image(filename: str):
    """Delete an uploaded reference image."""
    settings = get_settings()
    upload_dir = Path(settings.get_upload_directory())

    # Validate filename (prevent path traversal)
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    file_path = upload_dir / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    try:
        file_path.unlink()
        log.info(f"Deleted reference image: {file_path}")
        return {"success": True}
    except Exception as e:
        log.error(f"Failed to delete file: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete file")


@router.get("/reference-file")
async def get_reference_file(path: str):
    """Serve a reference image file from the library."""
    from fastapi.responses import FileResponse
    from core.profile_context import get_current_profile, set_current_profile

    settings = get_settings()
    profile_id = get_current_profile()

    # Resolve the path
    file_path = Path(path).resolve()

    # Security check: ensure the file is within a configured profile folder or controlnet cache
    import app_dirs

    allowed = False
    for folder in settings.get_folders_for_profile(profile_id):
        try:
            folder_path = Path(folder.path).resolve()
            file_path.relative_to(folder_path)
            allowed = True
            break
        except ValueError:
            continue

    if not allowed:
        from storage_service import managed_object_root
        try:
            file_path.relative_to(managed_object_root(profile_id).resolve())
            allowed = True
        except ValueError:
            pass

    # Also allow controlnet cache, reference prep cache, and upload directories
    if not allowed:
        for cache_name in ("controlnet-cache", "reference-prep-cache"):
            try:
                cache_dir = app_dirs.get_cache_dir() / cache_name
                file_path.relative_to(cache_dir.resolve())
                allowed = True
                break
            except ValueError:
                continue

    if not allowed:
        try:
            upload_dir = Path(settings.get_upload_directory()).resolve()
            file_path.relative_to(upload_dir)
            allowed = True
        except ValueError:
            pass

    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    # Determine media type
    suffix = file_path.suffix.lower()
    media_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }
    media_type = media_types.get(suffix, "application/octet-stream")

    return FileResponse(file_path, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.get("/reference-video-file")
async def get_reference_video_file(path: str):
    """Serve a reference video file from the library."""
    from fastapi.responses import FileResponse
    from core.profile_context import get_current_profile, set_current_profile

    settings = get_settings()
    profile_id = get_current_profile()

    # Resolve the path
    file_path = Path(path).resolve()

    # Security check: ensure the file is within a configured profile folder
    allowed = False
    for folder in settings.get_folders_for_profile(profile_id):
        try:
            folder_path = Path(folder.path).resolve()
            file_path.relative_to(folder_path)
            allowed = True
            break
        except ValueError:
            continue

    if not allowed:
        from storage_service import managed_object_root
        try:
            file_path.relative_to(managed_object_root(profile_id).resolve())
            allowed = True
        except ValueError:
            pass

    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    # Determine media type
    suffix = file_path.suffix.lower()
    media_types = {
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mov": "video/quicktime",
        ".avi": "video/x-msvideo",
        ".mkv": "video/x-matroska"
    }
    media_type = media_types.get(suffix, "video/mp4")

    return FileResponse(file_path, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.post("/upload-reference-video")
async def upload_reference_video(
    file: UploadFile = File(...),
    project_id: Optional[int] = Form(None),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Upload a reference video for video upscale tasks.

    The video is uploaded directly into the library with a database record,
    so it won't be lost if referenced in generation data.

    Returns the path and metadata of the uploaded file.
    """
    from upload_service import get_upload_service, UploadError

    if project_id is not None:
        await get_project_or_404(session, project_id)

    try:
        upload_service = get_upload_service()
        content = await file.read()
        media_item, file_path = await upload_service.upload_file(
            content, file.filename or "upload.mp4", project_id=project_id
        )

        return {
            "path": file_path,
            "filename": Path(file_path).name,
            "media_id": media_item.id,
            "file_hash": media_item.file_hash,
            "width": media_item.width,
            "height": media_item.height,
        }
    except UploadError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error(f"Failed to upload reference video: {e}")
        raise HTTPException(status_code=500, detail="Failed to upload file")


@router.get("/reference-audio-file")
async def get_reference_audio_file(path: str):
    """Serve a reference audio file from the library."""
    from fastapi.responses import FileResponse
    from core.profile_context import get_current_profile, set_current_profile

    settings = get_settings()
    profile_id = get_current_profile()

    # Resolve the path
    file_path = Path(path).resolve()

    # Security check: ensure the file is within a configured profile folder
    allowed = False
    for folder in settings.get_folders_for_profile(profile_id):
        try:
            folder_path = Path(folder.path).resolve()
            file_path.relative_to(folder_path)
            allowed = True
            break
        except ValueError:
            continue

    if not allowed:
        from storage_service import managed_object_root
        try:
            file_path.relative_to(managed_object_root(profile_id).resolve())
            allowed = True
        except ValueError:
            pass

    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    # Determine media type
    suffix = file_path.suffix.lower()
    media_types = {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".flac": "audio/flac",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".ogg": "audio/ogg",
        ".opus": "audio/opus",
    }
    media_type = media_types.get(suffix, "application/octet-stream")

    return FileResponse(file_path, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.post("/upload-reference-audio")
async def upload_reference_audio(
    file: UploadFile = File(...),
    project_id: Optional[int] = Form(None),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Upload a reference audio file for audio-input tasks (lip-sync, avatar, etc.).

    The audio is uploaded directly into the library with a database record,
    so it won't be lost if referenced in generation data.

    Returns the path and metadata of the uploaded file.
    """
    from upload_service import get_upload_service, UploadError

    if project_id is not None:
        await get_project_or_404(session, project_id)

    try:
        upload_service = get_upload_service()
        content = await file.read()
        media_item, file_path = await upload_service.upload_file(
            content, file.filename or "upload.mp3", project_id=project_id
        )

        return {
            "path": file_path,
            "filename": Path(file_path).name,
            "media_id": media_item.id,
            "file_hash": media_item.file_hash,
            "width": media_item.width,
            "height": media_item.height,
        }
    except UploadError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error(f"Failed to upload reference audio: {e}")
        raise HTTPException(status_code=500, detail="Failed to upload file")


@router.delete("/upload-reference-video/{filename}")
async def delete_reference_video(filename: str):
    """Delete an uploaded reference video."""
    settings = get_settings()
    upload_dir = Path(settings.get_upload_directory())

    # Validate filename (prevent path traversal)
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    file_path = upload_dir / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    try:
        file_path.unlink()
        log.info(f"Deleted reference video: {file_path}")
        return {"success": True}
    except Exception as e:
        log.error(f"Failed to delete video file: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete file")


@router.post("/upload-mask")
async def upload_mask_image(file: UploadFile = File(...)):
    """
    Upload a mask image for inpainting tasks.

    The mask should be:
    - White (255, 255, 255) = area to inpaint
    - Black (0, 0, 0) = area to preserve

    Returns the path of the uploaded file.
    """
    settings = get_settings()
    upload_dir = Path(settings.get_upload_directory())
    upload_dir.mkdir(parents=True, exist_ok=True)

    # Generate unique filename
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ext = Path(file.filename).suffix if file.filename else ".png"
    filename = f"mask_{timestamp}_{uuid.uuid4().hex[:8]}{ext}"
    file_path = upload_dir / filename

    try:
        # Save file
        content = await file.read()
        with open(file_path, "wb") as f:
            f.write(content)

        log.info(f"Uploaded mask image: {file_path}")
        return {"path": str(file_path), "filename": filename}
    except Exception as e:
        log.error(f"Failed to upload mask image: {e}")
        raise HTTPException(status_code=500, detail="Failed to upload mask")


@router.post("/upload-paint-layer")
async def upload_paint_layer(file: UploadFile = File(...)):
    """
    Upload a paint layer image (transparent PNG with paint strokes).
    Used for per-reference-image painting before generation.
    Returns the path of the uploaded file.
    """
    settings = get_settings()
    upload_dir = Path(settings.get_upload_directory())
    upload_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"paint_layer_{timestamp}_{uuid.uuid4().hex[:8]}.png"
    file_path = upload_dir / filename

    try:
        content = await file.read()
        with open(file_path, "wb") as f:
            f.write(content)

        log.info(f"Uploaded paint layer: {file_path}")
        return {"path": str(file_path), "filename": filename}
    except Exception as e:
        log.error(f"Failed to upload paint layer: {e}")
        raise HTTPException(status_code=500, detail="Failed to upload paint layer")


def _validate_media_source_path(path: str) -> Path:
    """Resolve a source path and ensure it lives in an allowed media location.

    Mirrors the allow-list used by /reference-file: a configured profile folder,
    the controlnet / reference-prep caches, or the upload directory. Raises 403
    for anything outside those, 404 if it doesn't exist.
    """
    import app_dirs

    settings = get_settings()
    profile_id = get_current_profile()
    file_path = Path(path).resolve()

    allowed = False
    for folder in settings.get_folders_for_profile(profile_id):
        try:
            file_path.relative_to(Path(folder.path).resolve())
            allowed = True
            break
        except ValueError:
            continue
    if not allowed:
        from storage_service import managed_object_root
        try:
            file_path.relative_to(managed_object_root(profile_id).resolve())
            allowed = True
        except ValueError:
            pass
    if not allowed:
        for cache_name in ("controlnet-cache", "reference-prep-cache"):
            try:
                file_path.relative_to((app_dirs.get_cache_dir() / cache_name).resolve())
                allowed = True
                break
            except ValueError:
                continue
    if not allowed:
        try:
            file_path.relative_to(Path(settings.get_upload_directory()).resolve())
            allowed = True
        except ValueError:
            pass

    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return file_path


@router.post("/extract-frame")
async def extract_video_frame(
    file: UploadFile | None = File(None),
    source_path: str | None = Form(None),
    position: str = Form("first"),
    time_seconds: float | None = Form(None),
):
    """
    Extract a still frame from a video and store it as a reference image.

    Frame grab happens at the UI ingestion point (when a video lands in an image
    slot): we turn the video into a still here, cache it in the non-library
    reference-prep cache, and from then on it behaves exactly like an image (prep,
    paint, etc. all apply to the still, and the still is what feeds the job).

    Source is either an uploaded file (e.g. an OS file drop) or a `source_path`
    pointing at a library/reference video. `position` is first | last | middle |
    custom (with `time_seconds`).

    Returns the path, filename, dimensions, captured timestamp, and source duration.
    """
    import os
    import tempfile
    import app_dirs
    from utils.video_frames import extract_frame_to_image

    tmp_path: str | None = None
    try:
        if file is not None:
            suffix = Path(file.filename or "video.mp4").suffix or ".mp4"
            fd, tmp_path = tempfile.mkstemp(suffix=suffix)
            with os.fdopen(fd, "wb") as f:
                f.write(await file.read())
            video_path: str | Path = tmp_path
        elif source_path:
            video_path = _validate_media_source_path(source_path)
        else:
            raise HTTPException(status_code=400, detail="Provide a file or source_path")

        try:
            img, time_used, duration, fps = await asyncio.to_thread(
                extract_frame_to_image, video_path, position, time_seconds  # type: ignore[arg-type]
            )
        except RuntimeError as e:
            # ffmpeg unavailable — factual message, surfaced to the user.
            raise HTTPException(status_code=422, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

        cache_dir = app_dirs.get_cache_dir() / "reference-prep-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        filename = f"video_frame_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.png"
        out_path = cache_dir / filename
        img.convert("RGB").save(out_path, "PNG")

        if source_path:
            from cache_tracking import track_derived_cache_paths
            await track_derived_cache_paths([out_path], source_path=video_path)

        log.info(f"Extracted video frame ({position}@{time_used:.2f}s): {out_path} ({img.width}x{img.height})")
        return {
            "path": str(out_path),
            "filename": filename,
            "width": img.width,
            "height": img.height,
            "time_seconds": time_used,
            "duration": duration,
            "fps": fps,
        }
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Failed to extract video frame: {e}")
        raise HTTPException(status_code=500, detail="Failed to extract video frame")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@router.get("/frame-preview")
async def frame_preview(source_path: str, t: float = 0.0, w: int = 512):
    """
    Downscaled JPEG of the frame at time `t` in a video, for live scrubbing in the
    frame picker. Returns bytes directly (no caching) — the committed frame is taken
    via /extract-frame. Uses the same seek as extract-frame so the preview matches
    what you'll get.
    """
    from io import BytesIO
    from fastapi.responses import StreamingResponse
    from PIL import Image
    from utils.video_frames import extract_frame_to_image

    video_path = _validate_media_source_path(source_path)
    try:
        # to_thread: the ffmpeg extraction would otherwise block the event loop
        img, _, _, _ = await asyncio.to_thread(extract_frame_to_image, video_path, "custom", t)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))

    if img.width > w:
        height = max(1, round(img.height * w / img.width))
        img = img.resize((w, height), Image.LANCZOS)

    buf = BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=80)
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/frame-strip")
async def frame_strip(source_path: str, count: int = 12, w: int = 96):
    """
    A cached horizontal montage of ~`count` frames sampled across a video, used as
    the frame-picker timeline. Generated once per (video, count, w) and reused.
    """
    import hashlib
    import app_dirs
    from fastapi.responses import FileResponse
    from utils.video_frames import build_filmstrip

    video_path = _validate_media_source_path(source_path)
    count = max(2, min(count, 24))
    w = max(32, min(w, 160))

    st = video_path.stat()
    key = hashlib.sha256(f"{video_path}|{st.st_mtime}|{st.st_size}|{count}|{w}".encode()).hexdigest()[:16]
    cache_dir = app_dirs.get_cache_dir() / "frame-strip-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / f"{key}.jpg"

    if not out_path.exists():
        # Off the event loop: building the montage shells out to ffmpeg ~count
        # times and takes seconds — inline it and every other request (including
        # the video file itself) stalls behind it.
        try:
            strip = await asyncio.to_thread(build_filmstrip, video_path, count, w)
        except (RuntimeError, ValueError) as e:
            raise HTTPException(status_code=422, detail=str(e))
        strip.save(out_path, "JPEG", quality=78)

    from cache_tracking import track_derived_cache_paths
    await track_derived_cache_paths([out_path], source_path=video_path)

    return FileResponse(out_path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/video-info")
async def video_info(source_path: str):
    """
    Duration + fps + dimensions for a library video. Drives the slideshow
    transport readout (frames mode needs the source frame rate, which media
    rows don't carry) and source-metadata params for cloud video tools.
    """
    from utils.video_frames import probe_video_stream_info

    video_path = _validate_media_source_path(source_path)
    return await asyncio.to_thread(probe_video_stream_info, video_path)


class ReferencePreprocessRequest(BaseModel):
    """Request body for full reference image preprocessing pipeline."""
    source_path: str
    flip: dict[str, bool | int] | None = None  # { horizontal?: bool, vertical?: bool, rotation?: 0|90|180|270 }
    crop: dict[str, float] | None = None  # { x, y, width, height, rotation? } normalized 0-1 rect (post-flip image) + optional rect rotation in clockwise degrees
    scale: dict[str, str | float | int] | None = None  # { mode: "factor"|"min_edge", factor?: float, min_edge?: int }
    preprocessor: str | None = None
    preprocessor_params: dict[str, int | float] | None = None
    extend_padding: dict[str, int | float] | None = None  # { top, bottom, left, right } as %
    extend_bg_color: str | None = None  # hex color e.g. "#000000"
    paint_layer_path: str | None = None


async def preprocess_reference_pipeline(request: ReferencePreprocessRequest) -> dict:
    """
    Full reference image preprocessing pipeline (cached).

    Applies in order:
    1. Flip / rotate (if flip provided)
    2. Crop (normalized rect of the post-flip image)
    3. Scale (resize by factor or min-edge)
    4. ControlNet preprocessor (if preprocessor provided)
    5. Canvas extension (if extend_padding provided, with bg color)
    6. Paint layer compositing (if paint_layer_path provided)

    Also returns base_path (result after steps 1-3, before paint) for the paint editor.

    Shared by the POST /preprocess-reference endpoint and the media-batch
    submission path (which applies uniform batch-safe prep per item server-side).

    Returns:
        { path, width, height, base_path?, base_width?, base_height? }
    """
    import hashlib
    import app_dirs
    from PIL import Image

    source = Path(request.source_path)
    if not source.exists():
        raise HTTPException(status_code=404, detail="Source image not found")

    # Build cache key from all inputs
    # v2: EXIF orientation applied to source — invalidates pre-fix entries
    # v3: crop rotation — pre-rotation code cached unrotated output under
    #     rotation-inclusive keys, so those entries must not be served
    cache_parts = ["v3", str(source.stat().st_mtime), str(source.stat().st_size)]
    if request.flip:
        cache_parts.append(f"flip:{json.dumps(request.flip, sort_keys=True)}")
    if request.crop:
        cache_parts.append(f"crop:{json.dumps(request.crop, sort_keys=True)}")
    if request.scale:
        cache_parts.append(f"scale:{json.dumps(request.scale, sort_keys=True)}")
    if request.preprocessor:
        cache_parts.append(f"preprocess:{request.preprocessor}")
        if request.preprocessor_params:
            cache_parts.append(f"params:{json.dumps(request.preprocessor_params, sort_keys=True)}")
    if request.extend_padding:
        cache_parts.append(f"extend:{json.dumps(request.extend_padding, sort_keys=True)}")
    if request.extend_bg_color:
        cache_parts.append(f"bg:{request.extend_bg_color}")
    if request.paint_layer_path:
        paint_path = Path(request.paint_layer_path)
        if paint_path.exists():
            cache_parts.append(f"paint:{paint_path.stat().st_mtime}:{paint_path.stat().st_size}")

    cache_hash = hashlib.sha256("|".join(cache_parts).encode()).hexdigest()[:16]
    cache_dir = app_dirs.get_cache_dir() / "reference-prep-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{cache_hash}.png"

    # Also compute base cache key (everything except paint)
    base_cache_parts = [p for p in cache_parts if not p.startswith("paint:")]
    base_cache_hash = hashlib.sha256("|".join(base_cache_parts).encode()).hexdigest()[:16]
    base_cache_path = cache_dir / f"{base_cache_hash}.png"

    has_paint = bool(request.paint_layer_path and Path(request.paint_layer_path).exists())

    def _collect_tracked_paths(controlnet_out: str | None = None) -> list[Path]:
        paths: list[Path] = [cache_path]
        if has_paint and base_cache_path.exists():
            paths.append(base_cache_path)
        if controlnet_out:
            paths.append(Path(controlnet_out))
        if has_paint and request.paint_layer_path:
            try:
                paint_p = Path(request.paint_layer_path).resolve(strict=False)
                upload_root = Path(get_settings().get_upload_directory()).resolve(strict=False)
                paint_p.relative_to(upload_root)
                paths.append(Path(request.paint_layer_path))
            except (ValueError, OSError):
                pass
        return paths

    # Check if fully cached
    if cache_path.exists() and (not has_paint or base_cache_path.exists()):
        from cache_tracking import track_derived_cache_paths
        await track_derived_cache_paths(_collect_tracked_paths(), source_path=source)
        img = Image.open(cache_path)
        result = {"path": str(cache_path), "width": img.width, "height": img.height}
        if has_paint and base_cache_path.exists():
            base_img = Image.open(base_cache_path)
            result["base_path"] = str(base_cache_path)
            result["base_width"] = base_img.width
            result["base_height"] = base_img.height
        return result

    controlnet_output_path: str | None = None
    try:
        # Step 1: Load source image (EXIF-oriented to match how the UI displays it)
        from utils.image_ops import open_oriented
        img = open_oriented(source).convert("RGBA")

        # Step 2: Flip / rotate (applied first so downstream stages see final orientation)
        if request.flip:
            if request.flip.get("horizontal"):
                img = img.transpose(Image.FLIP_LEFT_RIGHT)
            if request.flip.get("vertical"):
                img = img.transpose(Image.FLIP_TOP_BOTTOM)
            rotation = int(request.flip.get("rotation", 0)) % 360
            if rotation:
                # PIL rotate() is counter-clockwise; negate for clockwise degrees.
                img = img.rotate(-rotation, expand=True)

        # Step 3: Crop — normalized left/top-anchored rect of the post-flip image,
        # optionally rotated (clockwise degrees) about its own center.
        if request.crop:
            cx = float(request.crop.get("x", 0.0))
            cy = float(request.crop.get("y", 0.0))
            cw = float(request.crop.get("width", 1.0))
            ch = float(request.crop.get("height", 1.0))
            rot = float(request.crop.get("rotation", 0.0) or 0.0)
            left = max(0, min(round(img.width * cx), img.width - 1))
            top = max(0, min(round(img.height * cy), img.height - 1))
            right = max(left + 1, min(round(img.width * (cx + cw)), img.width))
            bottom = max(top + 1, min(round(img.height * (cy + ch)), img.height))
            if rot:
                # Rotate the image about the rect center so the rotated rect
                # becomes the axis-aligned box below. PIL rotates content
                # counter-clockwise for positive angles, which is exactly the
                # inverse of the rect's clockwise rotation. Areas revealed by
                # the rotation fill transparent (black once flattened to RGB).
                center = ((left + right) / 2, (top + bottom) / 2)
                img = img.rotate(rot, center=center, resample=Image.BICUBIC)
            if rot or (left, top, right, bottom) != (0, 0, img.width, img.height):
                img = img.crop((left, top, right, bottom))

        # Step 4: Scale
        if request.scale:
            mode = request.scale.get("mode", "factor")
            if mode == "factor":
                factor = float(request.scale.get("factor", 1.0))
                if factor != 1.0:
                    new_w = max(1, round(img.width * factor))
                    new_h = max(1, round(img.height * factor))
                    img = img.resize((new_w, new_h), Image.LANCZOS)
            elif mode == "min_edge":
                min_edge = int(request.scale.get("min_edge", 512))
                current_min = min(img.width, img.height)
                if current_min != min_edge and current_min > 0:
                    factor = min_edge / current_min
                    new_w = max(1, round(img.width * factor))
                    new_h = max(1, round(img.height * factor))
                    img = img.resize((new_w, new_h), Image.LANCZOS)
            elif mode == "megapixels":
                target_mp = float(request.scale.get("megapixels", 1.0))
                current_mp = (img.width * img.height) / 1_000_000
                if current_mp > 0 and abs(current_mp - target_mp) > 0.01:
                    factor = (target_mp / current_mp) ** 0.5
                    new_w = max(1, round(img.width * factor))
                    new_h = max(1, round(img.height * factor))
                    img = img.resize((new_w, new_h), Image.LANCZOS)

        # Step 5: Apply controlnet preprocessor
        if request.preprocessor:
            intermediate_path = cache_dir / f"{cache_hash}_intermediate.png"
            img.convert("RGB").save(intermediate_path)

            from controlnet import preprocess, PREPROCESSORS
            if request.preprocessor not in PREPROCESSORS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown preprocessor: {request.preprocessor}. Available: {sorted(PREPROCESSORS)}"
                )
            output_path, width, height = await preprocess(
                str(intermediate_path), request.preprocessor, request.preprocessor_params
            )
            intermediate_path.unlink(missing_ok=True)
            controlnet_output_path = output_path
            img = Image.open(output_path).convert("RGBA")

        # Step 6: Extend canvas
        if request.extend_padding:
            p = request.extend_padding
            top = int(img.height * p.get("top", 0) / 100)
            bottom = int(img.height * p.get("bottom", 0) / 100)
            left = int(img.width * p.get("left", 0) / 100)
            right = int(img.width * p.get("right", 0) / 100)

            if top > 0 or bottom > 0 or left > 0 or right > 0:
                new_width = img.width + left + right
                new_height = img.height + top + bottom
                # Parse background color
                bg_rgba = (0, 0, 0, 255)  # default black
                if request.extend_bg_color:
                    hex_color = request.extend_bg_color.lstrip("#")
                    if len(hex_color) == 6:
                        r, g, b = int(hex_color[0:2], 16), int(hex_color[2:4], 16), int(hex_color[4:6], 16)
                        bg_rgba = (r, g, b, 255)
                extended = Image.new("RGBA", (new_width, new_height), bg_rgba)
                extended.paste(img, (left, top), img if img.mode == "RGBA" else None)
                img = extended

        # Save base image (before paint) for the paint editor
        base_result = {}
        if has_paint:
            if not base_cache_path.exists():
                img.convert("RGB").save(base_cache_path, "PNG")
            base_result = {
                "base_path": str(base_cache_path),
                "base_width": img.width,
                "base_height": img.height,
            }

        # Step 7: Composite paint layer
        if has_paint:
            paint_path = Path(request.paint_layer_path)
            paint_layer = Image.open(paint_path).convert("RGBA")
            # Resize paint layer to match current image if needed
            if paint_layer.size != img.size:
                paint_layer = paint_layer.resize(img.size, Image.LANCZOS)
            img = Image.alpha_composite(img, paint_layer)

        # Save final result
        img.convert("RGB").save(cache_path, "PNG")
        from cache_tracking import track_derived_cache_paths
        await track_derived_cache_paths(
            _collect_tracked_paths(controlnet_output_path),
            source_path=source,
        )
        result = {"path": str(cache_path), "width": img.width, "height": img.height}
        result.update(base_result)
        return result

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Reference preprocessing failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Reference preprocessing failed: {e}")


@router.post("/preprocess-reference")
async def preprocess_reference(request: ReferencePreprocessRequest):
    """Full reference image preprocessing pipeline. See preprocess_reference_pipeline."""
    return await preprocess_reference_pipeline(request)


@router.post("/upload-bulk")
async def upload_bulk(
    files: List[UploadFile] = File(...),
    marker_ids: Optional[str] = Form(None),
    project_id: Optional[int] = Form(None),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Upload multiple files to the library.

    Used by the drag-drop feature to upload multiple files at once.
    Returns success/failure for each file.

    Args:
        files: List of files to upload
        marker_ids: Comma-separated list of marker IDs to apply to uploaded media
    """
    from upload_service import get_upload_service, UploadError
    from database import Marker
    from sqlalchemy import select

    try:
        upload_service = get_upload_service()
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    if project_id is not None:
        await get_project_or_404(session, project_id)

    # Parse marker IDs
    auto_marker_ids = []
    if marker_ids:
        try:
            auto_marker_ids = [int(id.strip()) for id in marker_ids.split(',') if id.strip()]
        except ValueError:
            pass  # Ignore invalid marker IDs

    # Validate markers exist
    valid_marker_ids = []
    if auto_marker_ids:
        result = await session.execute(
            select(Marker.id).where(Marker.id.in_(auto_marker_ids))
        )
        valid_marker_ids = [row[0] for row in result.fetchall()]

    results = []
    for file in files:
        try:
            content = await file.read()
            media_item, file_path = await upload_service.upload_file(
                content,
                file.filename or "upload.png",
                project_id=project_id,
            )

            # Apply markers if specified
            if valid_marker_ids:
                from asset_association_service import asset_for_media, set_asset_marker

                asset = await asset_for_media(
                    session,
                    media_item.id,
                    promote=True,
                    origin_type="upload",
                )
                if asset is None:
                    raise RuntimeError("Uploaded Asset was not materialized")
                for marker_id in valid_marker_ids:
                    await set_asset_marker(
                        session,
                        asset_id=asset.id,
                        marker_id=marker_id,
                        add=True,
                    )
                await session.commit()

            results.append({
                "filename": file.filename,
                "status": "success",
                "path": file_path,
                "media_id": media_item.id,
                "file_hash": media_item.file_hash,
                "width": media_item.width,
                "height": media_item.height,
            })
        except Exception as e:
            results.append({
                "filename": file.filename,
                "status": "error",
                "error": str(e),
            })

    total = len(results)
    success = len([r for r in results if r["status"] == "success"])
    errors = total - success

    if success > 0 and project_id is not None:
        from project_service import broadcast_project_assets_changed
        await broadcast_project_assets_changed(
            project_id,
            media_ids=[r["media_id"] for r in results if r["status"] == "success"],
            action="added",
        )

    if success > 0:
        from telemetry import get_telemetry_client
        get_telemetry_client().track("media_uploaded", {
            "fileCount": success,
        }, category="library")

    return {
        "total": total,
        "success": success,
        "errors": errors,
        "results": results,
    }


class ControlnetPreprocessRequest(BaseModel):
    """Request body for controlnet preprocessing."""
    source_path: str
    preprocessor: str
    preprocessor_params: dict[str, int | float] | None = None


@router.post("/preprocess-controlnet")
async def preprocess_controlnet(request: ControlnetPreprocessRequest):
    """
    Preprocess an image for controlnet workflows.

    Applies the specified preprocessor (canny, depth, lineart, pose) to the
    source image and returns the path to the processed result. Results are
    cached by file hash + preprocessor type.

    Args:
        request: source_path (image file path) and preprocessor (canny/depth/lineart/pose)

    Returns:
        { path, width, height }
    """
    from controlnet import preprocess, PREPROCESSORS

    if request.preprocessor not in PREPROCESSORS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown preprocessor: {request.preprocessor}. Available: {sorted(PREPROCESSORS)}"
        )

    source = Path(request.source_path)
    if not source.exists():
        raise HTTPException(status_code=404, detail="Source image not found")

    try:
        output_path, width, height = await preprocess(str(source), request.preprocessor, request.preprocessor_params)
        from cache_tracking import track_derived_cache_paths
        await track_derived_cache_paths([output_path], source_path=source)

        from telemetry import get_telemetry_client
        get_telemetry_client().track("controlnet_preview_used", category="generation")

        return {"path": output_path, "width": width, "height": height}
    except Exception as e:
        log.error(f"Controlnet preprocessing failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Preprocessing failed: {e}")


@router.get("/controlnet-preview")
async def get_controlnet_preview(path: str):
    """Serve a controlnet preprocessed preview image from the cache."""
    from fastapi.responses import FileResponse

    file_path = Path(path).resolve()

    # Security: only serve files from cache directories
    import app_dirs
    allowed = False
    for cache_name in ("controlnet-cache", "reference-prep-cache"):
        try:
            cache_dir = app_dirs.get_cache_dir() / cache_name
            file_path.relative_to(cache_dir.resolve())
            allowed = True
            break
        except ValueError:
            continue
    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Preview not found")

    return FileResponse(file_path, media_type="image/png", headers={"Cache-Control": "no-store"})


# Output roots a client may name on the public submit route. The queue and
# finalizer support more dispositions than this, but the others are server-owned
# (batch membership, ephemeral flow runs) and must not be mintable by a client.
CLIENT_OUTPUT_CONTEXT_KINDS = frozenset({"working_document"})


async def _resolve_output_disposition(
    session: AsyncSession, request: GenerationJobRequest
) -> tuple[str, str | None, str | None]:
    """Validate the requested output disposition and prove the root exists."""
    disposition = request.output_disposition or "asset"
    kind = request.output_context_kind
    context_id = request.output_context_id

    if disposition == "asset":
        if kind or context_id:
            raise HTTPException(
                status_code=400,
                detail="asset output cannot have a context root",
            )
        return "asset", None, None

    if disposition == "revision":
        # The result becomes the named Asset's next version.
        from container_service import CONTAINER_TYPES

        if kind != "asset" or not context_id:
            raise HTTPException(
                status_code=400, detail="revision output must name an Asset"
            )
        asset = await session.get(Asset, _as_int(context_id))
        if (
            asset is None
            or asset.state != "active"
            or asset.deleted_at is not None
            or asset.asset_type in CONTAINER_TYPES
        ):
            raise HTTPException(status_code=404, detail="Asset not found")
        return "revision", "asset", str(asset.id)

    if disposition != "context":
        raise HTTPException(
            status_code=400,
            detail=f"Output disposition not available on this route: {disposition}",
        )
    if kind not in CLIENT_OUTPUT_CONTEXT_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"Output context kind not available on this route: {kind}",
        )
    if not context_id:
        raise HTTPException(
            status_code=400, detail="context output requires a context root"
        )

    document = (
        await session.execute(
            select(WorkingDocument).where(
                WorkingDocument.id == _as_int(context_id),
                WorkingDocument.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if document is None:
        raise HTTPException(status_code=404, detail="Working document not found")

    return "context", kind, str(document.id)


def _as_int(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid context root id")


# A tile lives until the first job is queued. Its submit holds the signal through
# prompt work. Keep a bounded set of early cancels too, since HTTP can reorder them.
_pending_tiles = WeakValueDictionary()
_early_cancels = OrderedDict()


class PendingCancel(BaseModel):
    client_ref: str = Field(min_length=1, max_length=100)


@router.post("/cancel-pending")
async def cancel_pending_generation(request: PendingCancel):
    key = (get_current_profile(), request.client_ref)
    signal = _pending_tiles.get(key)
    if signal is not None:
        signal.set()
    else:
        _early_cancels[key] = None
        if len(_early_cancels) > 1024:
            _early_cancels.popitem(last=False)
    return {"status": "ok"}


def _pending_guard(client_ref: Optional[str]) -> Callable[[], None]:
    signal = asyncio.Event()
    if client_ref:
        key = (get_current_profile(), client_ref)
        signal = _pending_tiles.setdefault(key, signal)
        if key in _early_cancels:
            del _early_cancels[key]
            signal.set()

    def check() -> None:
        if signal.is_set():
            raise HTTPException(status_code=409, detail="Generation cancelled")

    return check


@router.post("/submit")
async def submit_generation_job(
    request: GenerationJobRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Submit a new generation job to the queue."""
    from generation_queue import get_generation_queue
    initial_fluent_gen = _capture_fluent_generation(request.prompt_options)
    generation_queue = get_generation_queue()
    provider_id = _provider_id_for_tool(request.tool_id)
    reservation_handed_to_queue = False
    await _reject_missing_project(session, request, generation_queue, provider_id)

    log.info(f"Received generation request: tool_id={request.tool_id}, task_type={request.task_type}")

    try:
        check_pending = _pending_guard(request.client_ref)
        check_pending()
        disposition, context_kind, context_id = await _resolve_output_disposition(
            session, request
        )

        # Build the single flat parameters dict with job metadata that needs tracking
        parameters = dict(request.parameters) if request.parameters else {}
        from prompt_stage import for_tile
        # The tile this submit came from hears which prompt step is running (prompt_stage).
        check_pending()
        with for_tile(request.client_ref):
            parameters = await _apply_generation_prompt_pipeline(
                parameters,
                tool_id=request.tool_id,
                task_type=request.task_type,
                prompt_options=request.prompt_options,
                prompt_preload=request.prompt_preload,
                generator_instance_id=request.generator_instance_id,
                project_id=request.project_id,
                forever=_should_consume_forever_reservation(request),
                initial_fluent_gen=initial_fluent_gen,
            )
        if request.prompt_metadata:
            parameters["prompt_metadata"] = request.prompt_metadata.model_dump()
        # A new version keeps its Asset's own markers and is never auto-deleted.
        versioning = disposition == "revision"
        auto_delete_duration = None if versioning else request.auto_delete_duration
        if versioning:
            parameters.pop("auto_marker_ids", None)
        elif request.auto_marker_ids:
            parameters["auto_marker_ids"] = request.auto_marker_ids

        if auto_delete_duration is not None:
            from generation_queue import parse_duration
            from telemetry import get_telemetry_client
            delta = parse_duration(auto_delete_duration)
            auto_delete_props = {"enabled": delta is not None}
            if delta is not None:
                auto_delete_props["durationMinutes"] = int(delta.total_seconds() // 60)
            get_telemetry_client().track(
                "auto_delete_configured", auto_delete_props, category="generation"
            )

        check_pending()
        await _retain_generation_inputs(session, parameters)
        check_pending()
        await _claim_forever_reservation(generation_queue, request, provider_id)
        check_pending()
        reservation_handed_to_queue = True
        job_id = await generation_queue.submit_job(
            generator_name=provider_id,  # Legacy field, use provider_id
            model_name=_model_name_for_tool(request.tool_id),
            folder_path=request.folder_path,
            parameters=parameters,
            auto_delete_duration=auto_delete_duration,
            generator_instance_id=request.generator_instance_id,
            backend_name=provider_id,  # Use provider_id as backend_name
            task_type=request.task_type,
            tool_id=request.tool_id,
            preset_id=request.preset_id,
            project_id=request.project_id,
            output_disposition=disposition,
            output_context_kind=context_kind,
            output_context_id=context_id,
            client_ref=request.client_ref,
            consume_pending_request=False,
        )

        return {"job_id": job_id, "status": "queued"}
    except HTTPException:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise
    except ValueError as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise HTTPException(status_code=400, detail=str(e))
    except EntitlementError as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise _entitlement_http_exception(e)
    except Exception as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        log.error(f"Error submitting generation job: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/submit-batch")
async def submit_batch_jobs(
    request: BatchJobRequest,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db_session)
):
    """Submit a batch of generation jobs from set inputs.

    When a set is provided for an input, the system expands it and creates
    individual jobs for each item. All jobs share a batch_id and results
    are collected into an output set.

    For multiple set inputs, computes the cartesian product of all items.
    """
    from generation_queue import get_generation_queue
    from structured_media import get_set_item_ids
    import itertools

    initial_fluent_gen = _capture_fluent_generation(request.prompt_options)
    generation_queue = get_generation_queue()
    provider_id = _provider_id_for_tool(request.tool_id)
    reservation_handed_to_queue = False
    await _reject_missing_project(session, request, generation_queue, provider_id)

    log.info(f"Received batch generation request: tool_id={request.tool_id}, task_type={request.task_type}")

    try:
        check_pending = _pending_guard(request.client_ref)
        check_pending()
        # Find all set inputs and expand them
        set_inputs = {}  # input_name -> list of media_ids
        regular_inputs = {}  # input_name -> value

        input_set_ids = []  # Track input set IDs for smart title generation

        for input_name, input_value in request.parameters.items():
            if isinstance(input_value, dict) and 'set_id' in input_value:
                # This is a set input - expand it
                set_id = input_value['set_id']

                # Validate the set exists and get its items
                result = await session.execute(
                    select(MediaItem).where(
                        MediaItem.id == set_id,
                        MediaItem.deleted_at.is_(None)
                    )
                )
                set_item = result.scalar_one_or_none()
                if not set_item:
                    raise HTTPException(status_code=404, detail=f"Set {set_id} not found")
                if set_item.file_format != 'stimmaset.json':
                    raise HTTPException(status_code=400, detail=f"Asset {set_id} is not a set")

                # Get the media IDs of items in the set
                item_ids = await get_set_item_ids(session, set_id)
                if not item_ids:
                    raise HTTPException(status_code=400, detail=f"Set {set_id} is empty")

                set_inputs[input_name] = item_ids
                input_set_ids.append(set_id)  # Track for smart title generation
                log.info(f"Expanded set input '{input_name}' (set_id={set_id}) to {len(item_ids)} items")
            else:
                regular_inputs[input_name] = input_value

        if not set_inputs:
            raise HTTPException(status_code=400, detail="No set inputs found. Use /submit for single-item jobs.")

        # Compute cartesian product of all set inputs
        set_names = list(set_inputs.keys())
        set_values = [set_inputs[name] for name in set_names]
        combinations = list(itertools.product(*set_values))

        total_jobs = len(combinations)
        if total_jobs > 100:
            raise HTTPException(
                status_code=400,
                detail=f"Batch too large: {total_jobs} jobs. Maximum is 100. Consider smaller sets."
            )

        log.info(f"Creating {total_jobs} jobs from cartesian product of {len(set_inputs)} set inputs")

        # Generate batch_id
        batch_id = str(uuid.uuid4())

        # Generate smart title upfront if user didn't provide one
        output_title = request.output_set_title
        log.info(
            "BATCH TITLE DEBUG: batch title state",
            has_output_set_title=bool(request.output_set_title),
            input_set_ids=input_set_ids,
        )
        if not output_title and input_set_ids:
            from structured_media import generate_smart_batch_title
            tool_name = _model_name_for_tool(request.tool_id)
            log.info(f"BATCH TITLE DEBUG: Calling generate_smart_batch_title with tool={tool_name}, task={request.task_type}")
            try:
                output_title = await generate_smart_batch_title(
                    session=session,
                    tool_name=tool_name,
                    task_type=request.task_type or "unknown",
                    input_set_ids=input_set_ids,
                )
                log.info(
                    "BATCH TITLE DEBUG: generate_smart_batch_title returned",
                    output_title_chars=len(output_title or ""),
                )
            except Exception as e:
                log.error(f"BATCH TITLE DEBUG: generate_smart_batch_title failed: {e}", exc_info=True)
            if output_title:
                log.info(
                    "Generated smart batch title upfront",
                    output_title_chars=len(output_title or ""),
                )

        prepared_jobs = []
        for idx, combination in enumerate(combinations):
            # Build the single flat parameters dict for this combination.
            # regular_inputs already carries every non-set param (prompt, steps,
            # cfg, loras, ...) since they all come from request.parameters.
            parameters = dict(regular_inputs)

            # Add the set items for this combination
            for i, input_name in enumerate(set_names):
                media_id = combination[i]
                # Get the media item to get its file path
                result = await session.execute(
                    select(MediaItem).where(MediaItem.id == media_id)
                )
                media_item = result.scalar_one_or_none()
                if media_item:
                    # Store both media_id and file_path for flexibility
                    parameters[input_name] = media_item.file_path
                    parameters[f"{input_name}_media_id"] = media_id

            # Store batch index for output ordering (0-based position in input)
            parameters["_batch_index"] = idx

            prepared_jobs.append(parameters)

        # Each child is queued as soon as its own prompt is ready (_queue_children_as_ready
        # has the failure rule); the response follows once every child has a job.
        async def before_first() -> None:
            check_pending()
            await _retain_generation_inputs(session, {"input_media_ids": sorted(set(input_set_ids))})

        async def create(parameters: Dict[str, Any], first: bool, error: Optional[str]) -> tuple[int, bool]:
            nonlocal reservation_handed_to_queue
            parameters = _with_request_metadata(parameters, request)
            if error is None:
                await _retain_generation_inputs(session, parameters)
            if first:
                check_pending()
                await _claim_forever_reservation(generation_queue, request, provider_id)
                check_pending()
                reservation_handed_to_queue = True
            fields = dict(
                generator_name=provider_id,
                model_name=_model_name_for_tool(request.tool_id),
                folder_path=request.folder_path,
                parameters=parameters,
                auto_delete_duration=request.auto_delete_duration,
                generator_instance_id=request.generator_instance_id,
                backend_name=provider_id,
                task_type=request.task_type,
                tool_id=request.tool_id,
                preset_id=request.preset_id,
                project_id=request.project_id,
                batch_id=batch_id,
                batch_total=total_jobs if first else None,  # Only the first job stores the total
                batch_output_title=output_title,
                batch_input_set_ids=input_set_ids if first else None,  # Kept for backwards compat
                output_disposition="container_member",
                output_context_kind="batch",
                output_context_id=batch_id,
                consume_pending_request=False,
                client_ref=request.client_ref,
            )
            return await _submit_batch_child(generation_queue, fields, error)

        check_pending()
        job_ids, any_failed = await _queue_children_as_ready(
            prepared_jobs, request, create, before_first, initial_fluent_gen=initial_fluent_gen,
        )
        if any_failed:
            background_tasks.add_task(_settle_batch, generation_queue, batch_id, get_current_profile())

        log.info(f"Created batch {batch_id} with {len(job_ids)} jobs")

        from telemetry import get_telemetry_client
        from pipeline_telemetry import tool_identity_props
        get_telemetry_client().track("batch_submitted", {
            "toolRef": tool_identity_props(request.tool_id).get("toolRef"),
            "jobCount": len(job_ids),
            "expandedFromSets": bool(set_inputs),
        }, category="generation")

        return BatchJobResponse(
            batch_id=batch_id,
            total_jobs=total_jobs,
            job_ids=job_ids
        )

    except HTTPException:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise
    except ValueError as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise HTTPException(status_code=400, detail=str(e))
    except EntitlementError as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise _entitlement_http_exception(e)
    except Exception as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        log.error(f"Error submitting batch generation jobs: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# Media fields whose lineage media-id companion uses a non-default name.
_BATCH_MEDIA_ID_FIELDS = {
    "input_images": "input_media_ids",
    "input_videos": "input_video_media_ids",
}

MEDIA_BATCH_MAX_JOBS = 100
_MEDIA_BATCH_FIELDS = {"input_images", "input_videos"}
_IMAGE_FORMATS = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tiff", "heic", "heif"}
_VIDEO_FORMATS = {"mp4", "mov", "avi", "mkv", "webm", "m4v", "mpg", "mpeg"}


async def _get_tool_parameter_schema(tool_id: str, session: AsyncSession) -> dict:
    from providers import ProviderRegistry

    registry = ProviderRegistry.get_instance()
    live = registry.get_tool(tool_id)
    if live:
        return live[1].parameter_schema or {}

    result = await session.execute(
        select(CachedProviderTool).where(
            CachedProviderTool.full_tool_id == tool_id,
            CachedProviderTool.deleted_at.is_(None),
        )
    )
    cached = result.scalar_one_or_none()
    if cached and cached.parameter_schema:
        try:
            return json.loads(cached.parameter_schema)
        except json.JSONDecodeError:
            log.warning(f"Cached parameter_schema for {tool_id} is invalid JSON")
    return {}


def _schema_media_type_for_field(field: str, schema: dict | None) -> str | None:
    if field == "input_images":
        return "image"
    if field == "input_videos":
        return "video"
    if not schema:
        return None
    text = " ".join(
        str(schema.get(k, ""))
        for k in ("format", "x-format", "x-control", "contentMediaType", "description")
    ).lower()
    if "video" in text or field.endswith("video") or field.endswith("videos"):
        return "video"
    if "image" in text or field.endswith("image") or field.endswith("images"):
        return "image"
    return None


def _media_item_type(item: MediaItem) -> str | None:
    fmt = (item.file_format or "").lower().lstrip(".")
    if fmt in _VIDEO_FORMATS:
        return "video"
    if fmt in _IMAGE_FORMATS:
        return "image"
    return None


@router.post("/submit-media-batch")
async def submit_media_batch_jobs(
    request: MediaBatchJobRequest,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db_session)
):
    """Submit a media-batch: run a tool once per item in one media slot.

    Sources the batch from media IDs (not a set). For each item the backend
    resolves the path, applies uniform batch-safe prep, injects that single item
    into the batched media field along with the constant inputs, and submits a
    normal generation job under a shared ``batch_id``.

    Outputs stay as individual library assets — grouping is presentation-only,
    so no output set is created (``_batch_presentation_only`` marker).
    """
    from generation_queue import get_generation_queue

    initial_fluent_gen = _capture_fluent_generation(request.prompt_options)
    generation_queue = get_generation_queue()

    field = request.batch_input.field
    media_ids = request.batch_input.media_ids
    provider_id = _provider_id_for_tool(request.tool_id)
    reservation_handed_to_queue = False
    await _reject_missing_project(session, request, generation_queue, provider_id)

    log.info(
        f"Received media-batch request: tool_id={request.tool_id}, "
        f"task_type={request.task_type}, field={field}, items={len(media_ids)}"
    )

    if not media_ids:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise HTTPException(status_code=400, detail="batch_input.media_ids is empty")
    if len(media_ids) > MEDIA_BATCH_MAX_JOBS:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise HTTPException(
            status_code=400,
            detail=f"Batch too large: {len(media_ids)} jobs. Maximum is {MEDIA_BATCH_MAX_JOBS}."
        )

    try:
        check_pending = _pending_guard(request.client_ref)
        check_pending()
        parameter_schema = await _get_tool_parameter_schema(request.tool_id, session)
        props = parameter_schema.get("properties") or {}
        if not props:
            raise HTTPException(status_code=400, detail=f"Tool schema not found for {request.tool_id}")
        if "mask" in props:
            raise HTTPException(status_code=400, detail="Mask tools are not supported in media-batch mode")
        if field not in _MEDIA_BATCH_FIELDS or field not in props:
            raise HTTPException(status_code=400, detail=f"Unsupported media-batch field: {field}")
        if props.get(field, {}).get("x-control") == "video_frame_picker":
            raise HTTPException(status_code=400, detail="Video frame picker inputs are not supported in media-batch mode")
        expected_batch_type = _schema_media_type_for_field(field, props.get(field))

        # Resolve every batched media item up front.
        id_to_path: dict[int, str] = {}
        for media_id in media_ids:
            result = await session.execute(
                select(MediaItem).where(
                    MediaItem.id == media_id,
                    MediaItem.deleted_at.is_(None),
                )
            )
            item = result.scalar_one_or_none()
            if not item:
                raise HTTPException(status_code=404, detail=f"Media item {media_id} not found")
            actual_type = _media_item_type(item)
            if expected_batch_type and actual_type and actual_type != expected_batch_type:
                raise HTTPException(
                    status_code=400,
                    detail=f"Media item {media_id} is a {actual_type}, but {field} expects {expected_batch_type}s",
                )
            id_to_path[media_id] = item.file_path

        # Resolve constant media inputs (same for every run).
        resolved_constants: dict[str, object] = {}
        for const_field, const_media_id in (request.constant_inputs or {}).items():
            if const_field == field:
                raise HTTPException(status_code=400, detail=f"Constant input cannot reuse batch field: {const_field}")
            if const_field not in props:
                raise HTTPException(status_code=400, detail=f"Unknown constant media field: {const_field}")
            expected_const_type = _schema_media_type_for_field(const_field, props.get(const_field))
            if expected_const_type is None:
                raise HTTPException(status_code=400, detail=f"Field is not a media input: {const_field}")
            if isinstance(const_media_id, bool) or not isinstance(const_media_id, int):
                raise HTTPException(status_code=400, detail=f"Constant media id for {const_field} must be an integer")
            result = await session.execute(
                select(MediaItem).where(
                    MediaItem.id == const_media_id,
                    MediaItem.deleted_at.is_(None),
                )
            )
            item = result.scalar_one_or_none()
            if not item:
                raise HTTPException(status_code=404, detail=f"Constant media item {const_media_id} not found")
            actual_type = _media_item_type(item)
            if actual_type and actual_type != expected_const_type:
                raise HTTPException(
                    status_code=400,
                    detail=f"Constant media item {const_media_id} is a {actual_type}, but {const_field} expects {expected_const_type}s",
                )
            const_media_id_field = _BATCH_MEDIA_ID_FIELDS.get(const_field, f"{const_field}_media_id")
            if const_field in _BATCH_MEDIA_ID_FIELDS:
                resolved_constants[const_field] = [item.file_path]
                resolved_constants[const_media_id_field] = [const_media_id]
            else:
                resolved_constants[const_field] = item.file_path
                resolved_constants[const_media_id_field] = const_media_id

        prep = request.prep or {}
        has_prep = any(
            prep.get(k) for k in (
                "scale", "flip", "crop", "preprocessor", "extend_padding",
            )
        )

        batch_id = str(uuid.uuid4())
        model_name = _model_name_for_tool(request.tool_id)
        media_id_field = _BATCH_MEDIA_ID_FIELDS.get(field, "input_media_ids")
        total_jobs = len(media_ids)

        prepared_jobs = []
        for idx, media_id in enumerate(media_ids):
            source_path = id_to_path[media_id]

            # Apply uniform batch-safe prep to this item (cached per source+settings).
            processed_path = source_path
            if has_prep:
                prep_req = ReferencePreprocessRequest(
                    source_path=source_path,
                    flip=prep.get("flip"),
                    crop=prep.get("crop"),
                    scale=prep.get("scale"),
                    preprocessor=prep.get("preprocessor"),
                    preprocessor_params=prep.get("preprocessor_params"),
                    extend_padding=prep.get("extend_padding"),
                    extend_bg_color=prep.get("extend_bg_color"),
                    # No paint layer in batch mode — painting is per-item.
                )
                prep_result = await preprocess_reference_pipeline(prep_req)
                processed_path = prep_result["path"]

            # Build the flat parameters dict for this single run.
            parameters = dict(request.parameters)
            parameters.update(resolved_constants)
            parameters[field] = [processed_path]
            parameters[media_id_field] = [media_id]

            # Preserve original media + prep metadata for lineage (one-element arrays,
            # matching the single-job shape produced by the frontend payload builder).
            if has_prep:
                parameters["_original_input_paths"] = [source_path]
                parameters["_input_preprocessors"] = [prep.get("preprocessor")]
                parameters["_input_preprocessor_params"] = [prep.get("preprocessor_params")]
                parameters["_input_scales"] = [prep.get("scale")]
                parameters["_input_flips"] = [prep.get("flip")]
                parameters["_input_crops"] = [prep.get("crop")]
                parameters["_input_extend_padding"] = [prep.get("extend_padding")]
                parameters["_input_extend_bg_colors"] = [prep.get("extend_bg_color")]
                parameters["_input_paint_layers"] = [None]

            parameters["_batch_index"] = idx
            # Presentation-only grouping: keep individuals in the library, no set.
            parameters["_batch_presentation_only"] = True

            prepared_jobs.append(parameters)

        # Each child is queued as soon as its own prompt is ready (_queue_children_as_ready
        # has the failure rule); the response follows once every child has a job.
        async def before_first() -> None:
            check_pending()
            retained_ids = set(media_ids)
            retained_ids.update(request.constant_inputs.values())
            await _retain_generation_inputs(session, {"input_media_ids": sorted(retained_ids)})

        async def create(parameters: Dict[str, Any], first: bool, error: Optional[str]) -> tuple[int, bool]:
            nonlocal reservation_handed_to_queue
            parameters = _with_request_metadata(parameters, request)
            if error is None:
                await _retain_generation_inputs(session, parameters)
            if first:
                check_pending()
                await _claim_forever_reservation(generation_queue, request, provider_id)
                check_pending()
                reservation_handed_to_queue = True
            fields = dict(
                generator_name=provider_id,
                model_name=model_name,
                folder_path=request.folder_path,
                parameters=parameters,
                auto_delete_duration=request.auto_delete_duration,
                generator_instance_id=request.generator_instance_id,
                backend_name=provider_id,
                task_type=request.task_type,
                tool_id=request.tool_id,
                preset_id=request.preset_id,
                project_id=request.project_id,
                batch_id=batch_id,
                batch_total=total_jobs if first else None,  # Only the first job stores the total
                batch_output_title=None,
                batch_input_set_ids=None,
                consume_pending_request=False,
                client_ref=request.client_ref,
            )
            return await _submit_batch_child(generation_queue, fields, error)

        check_pending()
        job_ids, any_failed = await _queue_children_as_ready(
            prepared_jobs, request, create, before_first, initial_fluent_gen=initial_fluent_gen,
        )
        if any_failed:
            background_tasks.add_task(_settle_batch, generation_queue, batch_id, get_current_profile())

        log.info(f"Created media-batch {batch_id} with {len(job_ids)} jobs")

        from telemetry import get_telemetry_client
        from pipeline_telemetry import tool_identity_props
        get_telemetry_client().track("batch_submitted", {
            "toolRef": tool_identity_props(request.tool_id).get("toolRef"),
            "jobCount": len(job_ids),
            "expandedFromSets": False,
        }, category="generation")

        return BatchJobResponse(
            batch_id=batch_id,
            total_jobs=total_jobs,
            job_ids=job_ids,
        )

    except HTTPException:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise
    except ValueError as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise HTTPException(status_code=400, detail=str(e))
    except EntitlementError as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        raise _entitlement_http_exception(e)
    except Exception as e:
        await _decline_unqueued_reserved_work(generation_queue, request, provider_id, reservation_handed_to_queue)
        log.error(f"Error submitting media-batch jobs: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


def _parse_completed_before(completed_before: Optional[str]):
    if completed_before is None:
        return None
    try:
        return datetime.fromisoformat(completed_before)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid completed_before timestamp")


@router.get("/jobs")
async def list_generation_jobs(
    status: Optional[str] = None,
    generator_instance_id: Optional[str] = None,
    feed_scope: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    order: str = Query("created_at", pattern="^(created_at|completed_at)$"),
    completed_before: Optional[str] = None,
    completed_before_id: Optional[int] = None
):
    """List generation jobs with optional filters.

    order=completed_at pages history in (completed_at DESC, id DESC) order;
    completed_before/completed_before_id anchor a keyset cursor in that order
    (jobs strictly older than the anchor).
    """
    from generation_queue import get_generation_queue
    generation_queue = get_generation_queue()
    jobs = await generation_queue.list_jobs(
        status=status,
        generator_instance_id=generator_instance_id,
        feed_scope=feed_scope,
        limit=limit,
        offset=offset,
        order=order,
        completed_before=_parse_completed_before(completed_before),
        completed_before_id=completed_before_id
    )
    return {"jobs": jobs, "count": len(jobs)}


@router.get("/jobs/completed-count")
async def count_completed_generation_jobs(
    generator_instance_id: Optional[str] = None,
    feed_scope: Optional[str] = None,
    completed_before: Optional[str] = None,
    completed_before_id: Optional[int] = None
):
    """Count visible completed jobs, optionally strictly older than a
    (completed_at, id) anchor. Used by the slideshow to size its full history."""
    from generation_queue import get_generation_queue
    generation_queue = get_generation_queue()
    count = await generation_queue.count_completed_jobs(
        generator_instance_id=generator_instance_id,
        feed_scope=feed_scope,
        completed_before=_parse_completed_before(completed_before),
        completed_before_id=completed_before_id
    )
    return {"count": count}


@router.get("/jobs/status")
async def get_job_statuses(
    ids: str = Query(..., description="Comma-separated list of job IDs"),
    session: AsyncSession = Depends(get_db_session)
):
    """Get status for multiple generation jobs."""
    try:
        job_ids = [int(id.strip()) for id in ids.split(',') if id.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job ID format")

    if not job_ids:
        return []

    # Query jobs with their exact Media and canonical Asset expiration.
    # Internal one-shot flow-as-tool jobs (stamped with _ephemeral_run_id in their
    # params) are never surfaced to the user, even when polled by explicit id.
    from sqlalchemy.orm import selectinload
    from sqlalchemy import func
    from database import Asset

    result = await session.execute(
        select(GenerationJob, MediaItem, Asset)
        .outerjoin(MediaItem, GenerationJob.result_media_id == MediaItem.id)
        .outerjoin(Asset, GenerationJob.result_asset_id == Asset.id)
        .where(GenerationJob.id.in_(job_ids))
        .where(func.json_extract(GenerationJob.parameters, '$._ephemeral_run_id').is_(None))
    )
    rows = result.all()

    # Helper to extract generation_time from media's generation_metadata
    def get_generation_time(media):
        if not media or not media.generation_metadata:
            return None
        try:
            gen_meta = json.loads(media.generation_metadata) if isinstance(media.generation_metadata, str) else media.generation_metadata
            # Check both direct and nested in parameters
            return gen_meta.get('generation_time') or (gen_meta.get('parameters') or {}).get('generation_time')
        except (json.JSONDecodeError, TypeError):
            return None

    # Return status for each job with full details for info/error modals
    from generation_queue import projected_job_parameters
    parameters = await projected_job_parameters(session, (j for j, _, _ in rows), (m for _, m, _ in rows))
    return [
        {
            "id": job.id,
            "status": job.status,
            "result_media_id": job.result_media_id,
            "result_asset_id": job.result_asset_id,
            "task_type": job.task_type,
            "media_trashed": media.deleted_at is not None if media else False,
            "media_deleted": media is None and job.result_media_id is not None,  # Had media but now gone
            "asset_trashed": bool(
                asset and (asset.state != "active" or asset.deleted_at is not None)
            ),
            "error": job.error,
            "model_name": job.model_name,
            "parameters": parameters[job.id],
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "expires_at": asset.expires_at.isoformat() if asset and asset.expires_at else None,
            # Transitional alias; the canonical deadline belongs to the Asset.
            "auto_delete_at": asset.expires_at.isoformat() if asset and asset.expires_at else None,
            "generation_time": get_generation_time(media),
            "file_format": media.file_format if media else None
        }
        for job, media, asset in rows
    ]


@router.get("/jobs/{job_id}")
async def get_generation_job(job_id: int):
    """Get details of a specific generation job."""
    from generation_queue import get_generation_queue
    generation_queue = get_generation_queue()
    job = await generation_queue.get_job(job_id, profile_id=get_current_profile())

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return job


@router.delete("/jobs/{job_id}")
async def cancel_generation_job(job_id: int, hard_delete: bool = Query(False)):
    """
    Cancel or delete a generation job.

    If hard_delete=false (default): Cancel a job if it's still queued or processing.
    If hard_delete=true: Permanently delete a failed or cancelled job from the database.
    """
    from generation_queue import get_generation_queue
    generation_queue = get_generation_queue()

    if hard_delete:
        success = await generation_queue.delete_job(job_id, get_current_profile())
        if not success:
            raise HTTPException(
                status_code=400,
                detail="Job not found or not in a deletable state (must be failed or cancelled)"
            )
        return {"success": True, "job_id": job_id, "deleted": True}
    else:
        success = await generation_queue.cancel_job(job_id, profile_id=get_current_profile())
        if not success:
            raise HTTPException(
                status_code=400,
                detail="Job not found or already completed"
            )
        return {"success": True, "job_id": job_id}


@router.post("/jobs/{job_id}/retry")
async def retry_generation_job(job_id: int, session: AsyncSession = Depends(get_db_session)):
    """Retry a failed generation job by resetting it to queued status with a new seed."""
    # Get the original job
    result = await session.execute(
        select(GenerationJob).where(GenerationJob.id == job_id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status not in ('failed', 'cancelled'):
        raise HTTPException(
            status_code=400,
            detail=f"Can only retry failed or cancelled jobs. Current status: {job.status}"
        )

    # Update the job with a new seed and reset status
    import random
    from sqlalchemy import update

    original_status = job.status
    original_parameters = job.parameters
    try:
        params = json.loads(original_parameters or "{}")
    except (json.JSONDecodeError, TypeError):
        params = {}
    if not isinstance(params, dict) or params.get("_scrubbed") is True:
        raise HTTPException(
            status_code=409,
            detail="Job inputs were cleared and can no longer be retried",
        )
    if job.batch_id:
        from database import Asset
        finalized = (
            await session.execute(
                select(Asset.id).where(
                    Asset.origin_type == "generation_batch",
                    Asset.origin_id == job.batch_id,
                )
            )
        ).scalar_one_or_none()
        if finalized is not None:
            raise HTTPException(
                status_code=409,
                detail="Batch has already finalized and can no longer be retried",
            )
    params['seed'] = random.randint(0, 2**32 - 1)  # New random seed

    # Telemetry run correlation: a retry is a new pipeline run launched from
    # a retry affordance — fresh runId, isRetry on the settle event.
    from pipeline_telemetry import new_run_id, reset_for_retry
    params['_run_id'] = new_run_id()
    params['_is_retry'] = True

    from generation_queue import get_generation_queue
    from prompt_rewrite import ExecutionPrompts, rules_for
    profile_id = get_current_profile()
    rules = rules_for(profile_id)
    schema = await _get_tool_parameter_schema(job.tool_id, session) if rules and job.tool_id else None
    try:
        params, prompts = ExecutionPrompts.prepare(rules, params, schema)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    params_match = (
        GenerationJob.parameters.is_(None)
        if original_parameters is None
        else GenerationJob.parameters == original_parameters
    )
    update_result = await session.execute(
        update(GenerationJob)
        .where(
            GenerationJob.id == job_id,
            GenerationJob.status == original_status,
            params_match,
        )
        .values(
            status='queued',
            parameters=json.dumps(params),
            error=None,
            created_at=datetime.utcnow(),
            started_at=None,
            completed_at=None,
            result_media_id=None,
        )
    )
    if (update_result.rowcount or 0) == 0:
        await session.rollback()
        session.expire_all()
        current = (
            await session.execute(select(GenerationJob).where(GenerationJob.id == job_id))
        ).scalar_one_or_none()
        if not current:
            raise HTTPException(status_code=404, detail="Job not found")
        try:
            current_params = json.loads(current.parameters or "{}")
        except (json.JSONDecodeError, TypeError):
            current_params = {}
        if not isinstance(current_params, dict) or current_params.get("_scrubbed") is True:
            raise HTTPException(
                status_code=409,
                detail="Job inputs were cleared and can no longer be retried",
            )
        if current.status not in ('failed', 'cancelled'):
            raise HTTPException(
                status_code=400,
                detail=f"Can only retry failed or cancelled jobs. Current status: {current.status}",
            )
        raise HTTPException(
            status_code=409,
            detail="Job changed concurrently and could not be retried",
        )

    reset_for_retry(job_id)
    queue = get_generation_queue()
    await queue.commit_submission(session, profile_id, job, prompts)
    session.expire_all()
    job = (
        await session.execute(select(GenerationJob).where(GenerationJob.id == job_id))
    ).scalar_one()
    queue.wake_workers()

    # Broadcast job queued event
    await ws_manager.broadcast('generation_job_queued', {
        'job': job.to_dict(),
        'generator_instance_id': job.generator_instance_id
    })

    return {
        "success": True,
        "job_id": job_id,
        "job": job.to_dict()
    }


@router.get("/api/media/{media_id}/generation-job")
async def get_media_generation_job(media_id: int, session: AsyncSession = Depends(get_db_session)):
    """Get the generation job that created this media item."""
    from database import Asset, GenerationJob
    from generation_queue import generation_job_detail

    # Find the generation job for this media item
    result = await session.execute(
        select(GenerationJob, Asset)
        .outerjoin(Asset, GenerationJob.result_asset_id == Asset.id)
        .where(GenerationJob.result_media_id == media_id)
    )
    row = result.one_or_none()

    if not row:
        return None

    return await generation_job_detail(session, *row)


# Helper functions for LoRA matching

def exact_match_loras(extracted_loras: List[Dict], available_loras: List[Dict]) -> List[Dict]:
    """
    Match extracted LoRAs against available LoRAs by exact name/path only.

    Args:
        extracted_loras: List of {"lora": "name", "weight": float}
        available_loras: List of lora configs from generator

    Returns:
        List of matched loras with proper names
    """
    import os

    matched = []

    for extracted in extracted_loras:
        extracted_name = (extracted.get("lora") or extracted.get("path") or "").lower()
        weight = extracted.get("weight", 1.0)

        if not extracted_name:
            continue

        # Extract basename from the extracted name (handles paths)
        extracted_basename = os.path.basename(extracted_name)

        # Try exact match (case insensitive) against name, path, or path suffix
        exact_match = next(
            (lora for lora in available_loras
             if lora['name'].lower() == extracted_name or
                lora.get('path', '').lower() == extracted_name or
                lora.get('path', '').lower().endswith(extracted_name)),
            None
        )

        if exact_match:
            matched.append({"lora": exact_match['name'], "weight": weight})
            log.info(f"Exact matched LoRA '{extracted_name}' -> '{exact_match['name']}'")
            continue

        # Try basename exact match (very common case - same file, different directory)
        basename_match = next(
            (lora for lora in available_loras
             if os.path.basename(lora.get('path', '')).lower() == extracted_basename),
            None
        )

        if basename_match:
            matched.append({"lora": basename_match['name'], "weight": weight})
            log.info(f"Basename matched LoRA '{extracted_name}' -> '{basename_match['name']}'")
            continue

        log.info(f"No exact match for LoRA '{extracted_name}', skipping")

    return matched




async def _resolve_source_inputs(db: AsyncSession, source_inputs: list) -> list:
    """Resolve source inputs to their current immutable Media payload metadata."""
    if not source_inputs:
        return []
    resolved = []
    for source in source_inputs:
        entry = dict(source)
        media_id = source.get("media_id")
        if media_id:
            result = await db.execute(
                select(MediaItem).filter(MediaItem.id == media_id, MediaItem.deleted_at.is_(None))
            )
            media = result.scalar_one_or_none()
            if media:
                entry.update({
                    "file_path": media.file_path,
                    "file_hash": media.file_hash,
                    "width": media.width,
                    "height": media.height,
                })
                resolved.append(entry)
            else:
                log.warning(f"Source input media_id={media_id} not found or deleted, skipping")
        elif source.get("file_path"):
            # No media_id, keep original file_path as fallback
            resolved.append(entry)
    return resolved


# Params whose meaning belongs to one tool's model and workflow: sampler and
# scheduler names, step counts, CFG and shift scales, denoise, and video frame
# timing differ across model families, and even between variants of one family
# (turbo/lightning distills vs base). Remix carries them only back into the
# exact tool that recorded them; any other tool keeps its own settings.
_TOOL_SPECIFIC_REMIX_PARAMS = ("cfg", "steps", "sampler", "scheduler", "denoise", "shift", "frame_count", "fps")


def _tool_specific_remix_params(params: Dict[str, Any], is_exact_match: bool) -> Dict[str, Any]:
    if not is_exact_match:
        return {}
    return {k: params[k] for k in _TOOL_SPECIFIC_REMIX_PARAMS if params.get(k) is not None}


@router.post("/config-from-media/{media_id}")
async def generate_config_from_media(
    media_id: int,
    target_tool_id: Optional[str] = Query(None, description="Target tool ID for compatibility filtering (full tool ID or database ID)"),
    db: AsyncSession = Depends(get_db_session)
):
    """
    Generate a generation config from an image's metadata or caption.

    This endpoint handles three cases:
    1. Image has generation_metadata from our system -> parse and return it
    2. Image has raw_metadata from other software -> use LLM to extract settings
    3. Image has an extracted prompt -> create default T2I config from it

    For videos, we only return the prompt (not model/params) since there's no
    "generate video" feature yet - the user will be sent to "Generate Image"
    which uses different models and parameters.

    Tool-specific params (sampler, scheduler, steps, cfg, shift, denoise,
    frame_count, fps) are returned only when target_tool_id is the exact tool
    that made the media; otherwise the target keeps its own settings.
    preserve_seed follows the same rule.

    Always includes input_media_id for potential img2img use.
    """
    settings = get_settings()
    from providers import ProviderRegistry

    from telemetry import get_telemetry_client
    get_telemetry_client().track("config_from_media_used", category="generation")

    # Get the media item
    result = await db.execute(select(MediaItem).filter(MediaItem.id == media_id))
    media_item = result.scalar_one_or_none()
    if not media_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Check if this is a video
    video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'gif'}
    is_video = media_item.file_format.lower() in video_formats if media_item.file_format else False

    # Base config with the remix source image available as an input
    base_config = {
        "input_media_id": media_id,
        # The remix source image itself, for tools that accept input images
        "remix_source_input": {
            "media_id": media_id,
            "file_path": media_item.file_path,
            "filename": Path(media_item.file_path).name if media_item.file_path else None,
        },
    }

    registry = ProviderRegistry.get_instance()

    # Get target tool info and LoRAs from provider
    target_tool_descriptor = None
    available_loras = []

    if target_tool_id:
        # Check if it's a full provider tool ID (contains colon) or a database ID
        if ':' in target_tool_id:
            # Full provider tool ID like "builtin:comfyui:text-to-image:z-image-turbo"
            result = registry.get_tool(target_tool_id)
            if result:
                _, target_tool_descriptor = result
                # Get LoRAs from the tool's parameter_schema
                loras_schema = target_tool_descriptor.parameter_schema.get('properties', {}).get('loras', {})
                path_enum = loras_schema.get('items', {}).get('properties', {}).get('path', {}).get('enum', [])
                name_enum = loras_schema.get('items', {}).get('properties', {}).get('name', {}).get('enum', [])
                available_loras = [
                    {'path': path, 'name': name_enum[i] if i < len(name_enum) else path}
                    for i, path in enumerate(path_enum)
                ]
        else:
            # Legacy database ID - try parsing as int
            try:
                db_tool_id = int(target_tool_id)
                target_tool_result = await db.execute(
                    select(Tool).where(Tool.id == db_tool_id)
                )
                target_tool = target_tool_result.scalar_one_or_none()
                if target_tool and target_tool.full_tool_id:
                    # Look up the provider tool to get LoRAs
                    result = registry.get_tool(target_tool.full_tool_id)
                    if result:
                        _, target_tool_descriptor = result
                        loras_schema = target_tool_descriptor.parameter_schema.get('properties', {}).get('loras', {})
                        path_enum = loras_schema.get('items', {}).get('properties', {}).get('path', {}).get('enum', [])
                        name_enum = loras_schema.get('items', {}).get('properties', {}).get('name', {}).get('enum', [])
                        available_loras = [
                            {'path': path, 'name': name_enum[i] if i < len(name_enum) else path}
                            for i, path in enumerate(path_enum)
                        ]
            except ValueError:
                log.warning(f"Invalid target_tool_id format: {target_tool_id}")

    # If no target tool, get LoRAs from all text-to-image tools (for general matching)
    if not available_loras:
        all_tools = registry.list_all_tools()
        seen_paths = set()
        for _, _, tool in all_tools:
            if tool.task_type in ('text-to-image', 'image-to-image'):
                loras_schema = tool.parameter_schema.get('properties', {}).get('loras', {})
                path_enum = loras_schema.get('items', {}).get('properties', {}).get('path', {}).get('enum', [])
                name_enum = loras_schema.get('items', {}).get('properties', {}).get('name', {}).get('enum', [])
                for i, path in enumerate(path_enum):
                    if path not in seen_paths:
                        seen_paths.add(path)
                        available_loras.append({
                            'path': path,
                            'name': name_enum[i] if i < len(name_enum) else path
                        })

    log.info(f"Available LoRAs: {len(available_loras)}, is_video: {is_video}, target_tool_id: {target_tool_id}")

    # Case 1: Already has generation metadata from our system
    if media_item.generation_metadata:
        try:
            gen_meta = json.loads(media_item.generation_metadata)
            params = gen_meta.get("parameters", {})

            # Extract source info for compatibility checking
            source_tool_id = gen_meta.get("tool_id")

            # Extract prompt_metadata if available (for "generate more" restoration)
            prompt_metadata = gen_meta.get("prompt_metadata")

            # Use original prompt (with wildcards) if available, otherwise use rendered prompt
            original_prompt = prompt_metadata.get("original_prompt") if prompt_metadata else None
            effective_prompt = original_prompt or gen_meta.get("prompt", "")

            is_exact_match = source_tool_id is not None and source_tool_id == target_tool_id
            tool_specific_params = _tool_specific_remix_params(params, is_exact_match)

            # For videos, return prompt + video-specific params + source inputs
            if is_video:
                rendered_prompt = gen_meta.get("prompt", "")
                video_config = {
                    **base_config,
                    "prompt": effective_prompt,
                    "negative_prompt": gen_meta.get("negative_prompt") or params.get("negative_prompt", ""),
                    "width": params.get("width"),
                    "height": params.get("height"),
                    "prompt_metadata": prompt_metadata,
                    "prompt_variants": {
                        "original": original_prompt or rendered_prompt,
                        "rendered": rendered_prompt,
                    },
                    "source_thumbnail_url": f"/api/media/file/{media_id}?size=thumbnail",
                    "source_prompt_snippet": (effective_prompt or ""),
                    "source_tool_id": source_tool_id,
                    # Surface the recorded seed so the remix banner can offer "Use Seed".
                    # preserve_seed stays False (videos default to a fresh seed); the
                    # button lets the user opt into reproducing the exact frame.
                    "seed": params.get("seed"),
                    "preserve_seed": False,
                }
                # Frame count/fps only back into the same tool; duration is
                # seconds everywhere.
                for key in ("frame_count", "fps"):
                    if key in tool_specific_params:
                        video_config[key] = tool_specific_params[key]
                if params.get("duration") is not None:
                    video_config["duration"] = params["duration"]
                # Include loras
                video_config["loras"] = params.get("loras", [])
                # Post-processing chain recorded in lineage (the steps that ran)
                if params.get("post_processing_chain"):
                    video_config["post_processing_chain"] = params["post_processing_chain"]
                # Include original source inputs (start/end frames) with resolved file paths
                raw_source_inputs = gen_meta.get("source_inputs", [])
                resolved = await _resolve_source_inputs(db, raw_source_inputs)

                # Fallback: if no source_inputs in metadata, look up parent via media_lineage
                if not resolved:
                    try:
                        lineage_result = await db.execute(
                            select(MediaLineage.source_media_id)
                            .filter(MediaLineage.media_id == media_id)
                        )
                        parent_ids = [row[0] for row in lineage_result.fetchall() if row[0]]
                        log.debug(f"Remix video {media_id}: lineage fallback found parent_ids: {parent_ids}")
                        for parent_id in parent_ids:
                            parent_result = await db.execute(
                                select(MediaItem).filter(MediaItem.id == parent_id, MediaItem.deleted_at.is_(None))
                            )
                            parent = parent_result.scalar_one_or_none()
                            if not parent:
                                continue
                            parent_is_video = parent.file_format and parent.file_format.lower() in video_formats if parent.file_format else False
                            if not parent_is_video:
                                resolved.append({
                                    "media_id": parent.id,
                                    "file_path": parent.file_path,
                                    "role": "start_image",
                                })
                                break  # Use first non-video parent as start frame
                    except Exception as e:
                        log.warning(f"Lineage fallback failed for media {media_id}: {e}")

                video_config["source_inputs"] = resolved
                # The elements it was made with, as for an image remix.
                video_config["elements"] = await _remix_elements(db, media_id)
                return video_config

            # Check both top-level and parameters dict for negative_prompt (backward compatibility)
            full_params = {
                "prompt": effective_prompt,
                "negative_prompt": gen_meta.get("negative_prompt") or params.get("negative_prompt", ""),
                "width": params.get("width", 848),
                "height": params.get("height", 1152),
                "seed": params.get("seed"),
                "loras": params.get("loras", []),
                **tool_specific_params,
            }

            # Post-processing chain recorded in lineage (the steps that ran) —
            # Remix merges it back into the on-screen chain.
            if params.get("post_processing_chain"):
                full_params["post_processing_chain"] = params["post_processing_chain"]

            preserve_seed = is_exact_match

            log.info(f"Compatibility check: source_tool_id={source_tool_id}, target_tool_id={target_tool_id}, "
                     f"is_exact_match={is_exact_match}")

            # Re-match loras when using a different tool
            source_loras = params.get("loras", [])
            if is_exact_match:
                # Same tool - use loras exactly as-is
                final_loras = source_loras
                log.info(f"Same tool - preserving {len(final_loras)} loras as-is")
            elif source_loras and available_loras:
                # Different tool - exact match loras against target tool's available loras
                final_loras = exact_match_loras(source_loras, available_loras)
                log.info(f"Different tool - exact matched {len(source_loras)} source loras to {len(final_loras)} target loras")
            else:
                final_loras = source_loras
                log.info(f"No loras to match or no available loras")

            # Update full_params with the matched loras
            full_params["loras"] = final_loras
            final_params = full_params

            # Build prompt_variants for frontend flexibility
            rendered_prompt = gen_meta.get("prompt", "")
            prompt_variants = {
                "original": original_prompt or rendered_prompt,
                "rendered": rendered_prompt,
            }

            return {
                **base_config,
                "generator_name": gen_meta.get("generator"),
                "model_name": gen_meta.get("model"),
                **final_params,
                # Include prompt metadata for restoring enhancement settings
                "prompt_metadata": prompt_metadata,
                # Prompt variants for remix feature
                "prompt_variants": prompt_variants,
                # Source thumbnail and prompt snippet for remix banner
                "source_thumbnail_url": f"/api/media/file/{media_id}?size=thumbnail",
                "source_prompt_snippet": (effective_prompt or ""),
                # Original source inputs (start/end frames, input images) with resolved file paths
                "source_inputs": await _resolve_source_inputs(db, gen_meta.get("source_inputs", [])),
                # The elements it was made with, and what each put on the run: Remix gives
                # those images and LoRAs back to the elements, not to the user's own.
                "elements": await _remix_elements(db, media_id),
                # Compatibility info
                "preserve_seed": preserve_seed,
                "source_tool_id": source_tool_id,
            }
        except json.JSONDecodeError:
            log.error(f"Failed to parse generation_metadata for media {media_id}")

    # Case 2: Has raw metadata from other software - use LLM to parse
    if media_item.raw_metadata:
        try:
            from llm import llm_complete_text

            # Call LLM to parse metadata
            prompt = get_prompt("metadata_to_generation") + "\n\n" + media_item.raw_metadata

            llm_output = await llm_complete_text(
                config=settings.agent_fast_llm,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1000,
                temperature=0.1,
            )
            log.debug(f"Received LLM metadata parse output for media {media_id} ({len(llm_output)} chars)")

            # Try to parse the JSON output from LLM
            try:
                # Extract JSON from markdown code blocks if present
                if "```json" in llm_output:
                    llm_output = llm_output.split("```json")[1].split("```")[0].strip()
                elif "```" in llm_output:
                    llm_output = llm_output.split("```")[1].split("```")[0].strip()

                parsed_config = json.loads(llm_output)
                log.debug(
                    f"Parsed metadata config from LLM for media {media_id}: "
                    f"keys={sorted(parsed_config.keys()) if isinstance(parsed_config, dict) else type(parsed_config).__name__}"
                )

                extracted_model = parsed_config.get("model_name")

                # For videos, only return the prompt
                if is_video:
                    return {
                        **base_config,
                        "prompt": parsed_config.get("prompt") or "",
                        "prompt_only": True,
                    }

                log.info(f"Case 2 (raw metadata): extracted_model={extracted_model}")

                # External software's sampler/steps/cfg don't map onto any of
                # our tools — carry only the portable params.
                full_params = {
                    "prompt": parsed_config.get("prompt") or "",
                    "negative_prompt": parsed_config.get("negative_prompt") or "",
                    "width": parsed_config.get("width") or 848,
                    "height": parsed_config.get("height") or 1152,
                    "seed": parsed_config.get("seed"),
                }
                final_params = full_params

                # Fuzzy match extracted loras against target model's available loras
                # Use target model's loras if available, otherwise fall back to default
                extracted_loras = parsed_config.get("loras") or []
                log.info(f"LLM extracted {len(extracted_loras)} LoRAs from metadata")
                matched_loras = exact_match_loras(extracted_loras, available_loras)
                log.info(f"Exact matching resulted in {len(matched_loras)} matched LoRAs")

                _ext_prompt = parsed_config.get("prompt") or ""
                return {
                    **base_config,
                    # generator_name and model_name not known for external metadata
                    **final_params,
                    "loras": matched_loras,
                    # Prompt variants
                    "prompt_variants": {
                        "original": _ext_prompt,
                        "rendered": _ext_prompt,
                    },
                    # Source thumbnail and prompt snippet for remix banner
                    "source_thumbnail_url": f"/api/media/file/{media_id}?size=thumbnail",
                    "source_prompt_snippet": _ext_prompt,
                    # External source - never preserve seed
                    "preserve_seed": False,
                }
            except json.JSONDecodeError as e:
                log.error(f"Failed to parse LLM output as JSON for media {media_id}: {e.msg} (pos {e.pos})")
        except Exception as e:
            log.error(f"Error calling LLM for metadata parsing: {e}", exc_info=True)

    # Case 3: Has an extracted prompt - use it as the prompt only
    # Use the recorded prompt from external metadata
    # DO NOT include sampling params - let the target tool use its own defaults
    prompt_text = media_item.extracted_prompt
    if prompt_text:
        # For videos, only return the prompt
        if is_video:
            return {
                **base_config,
                "prompt": prompt_text,
                "prompt_only": True,
            }

        return {
            **base_config,
            # No generator/model info from prompt/caption only
            "prompt": prompt_text,
            "negative_prompt": "",
            # Only include dimensions, NOT sampling params (cfg, steps, sampler, etc.)
            # Let the target tool keep its own defaults
            "width": 848,
            "height": 1152,
            "loras": [],
            # Prompt variants
            "prompt_variants": {
                "original": prompt_text,
                "rendered": prompt_text,
            },
            # Source thumbnail and prompt snippet for remix banner
            "source_thumbnail_url": f"/api/media/file/{media_id}?size=thumbnail",
            "source_prompt_snippet": prompt_text,
            # Signal frontend to disable all existing loras since we don't know what the image needs
            "disable_all_loras": True,
            "preserve_seed": False,
        }

    # No usable data found
    raise HTTPException(
        status_code=400,
        detail="No generation metadata, raw metadata, or extracted prompt found for this image"
    )


@router.get("/config-from-media/{media_id}/compatibility")
async def get_media_compatibility(media_id: int, db: AsyncSession = Depends(get_db_session)):
    """
    Get compatibility info for a media item with all available text-to-image tools.

    Used by the frontend to rank/highlight tools in the "Generate more like this" menu.

    Returns tool compatibility rankings:
    - exact: Same tool that created the image
    - other: Different tool
    """
    # Get the media item
    result = await db.execute(select(MediaItem).filter(MediaItem.id == media_id))
    media_item = result.scalar_one_or_none()
    if not media_item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Extract source tool ID from metadata
    source_tool_id = None
    if media_item.generation_metadata:
        try:
            gen_meta = json.loads(media_item.generation_metadata)
            source_tool_id = gen_meta.get("tool_id")
        except json.JSONDecodeError:
            pass

    # Get all text-to-image tools
    tools_result = await db.execute(
        select(Tool)
        .where(Tool.task_type == "text-to-image")
        .where(Tool.deleted_at == None)
    )
    tools = tools_result.scalars().all()

    # Compute compatibility for each tool (simple: exact match or other)
    tool_compatibility = []
    for tool in tools:
        is_exact = (source_tool_id is not None and
                    tool.full_tool_id is not None and
                    source_tool_id == tool.full_tool_id)
        match_type = "exact" if is_exact else "other"
        label = "Exact match" if is_exact else None

        tool_compatibility.append({
            "tool_id": tool.id,
            "match_type": match_type,
            "label": label,
        })

    # Sort: exact matches first
    tool_compatibility.sort(key=lambda x: 0 if x["match_type"] == "exact" else 1)

    return {
        "source_tool_id": source_tool_id,
        "tool_compatibility": tool_compatibility,
    }


# Task Defaults API Endpoints

@router.get("/defaults/{task_type}")
async def get_task_defaults(task_type: str, scope: str = "global", session: AsyncSession = Depends(get_db_session)):
    """
    Get user default parameters for a task type.

    Args:
        task_type: The task type (text-to-image, image-to-image, etc.)
        scope: The scope for defaults ("global" or specific scope like "chat-xyz")
    """
    from database import TaskDefaults

    result = await session.execute(
        select(TaskDefaults).where(
            TaskDefaults.task_type == task_type,
            TaskDefaults.scope == scope
        )
    )
    defaults = result.scalar_one_or_none()

    if not defaults:
        # Return empty defaults, not an error
        return {"task_type": task_type, "scope": scope, "parameters": {}}

    return {
        "task_type": defaults.task_type,
        "scope": defaults.scope,
        "parameters": json.loads(defaults.parameters)
    }


@router.put("/defaults/{task_type}")
async def set_task_defaults(task_type: str, parameters: dict, scope: str = "global", session: AsyncSession = Depends(get_db_session)):
    """
    Set user default parameters for a task type.

    Args:
        task_type: The task type (text-to-image, image-to-image, etc.)
        parameters: The default parameters to save
        scope: The scope for defaults ("global" or specific scope like "chat-xyz")
    """
    from database import TaskDefaults
    from datetime import datetime

    # Check if defaults exist for this task/scope
    result = await session.execute(
        select(TaskDefaults).where(
            TaskDefaults.task_type == task_type,
            TaskDefaults.scope == scope
        )
    )
    defaults = result.scalar_one_or_none()

    if defaults:
        # Update existing
        defaults.parameters = json.dumps(parameters)
        defaults.updated_at = datetime.utcnow()
    else:
        # Create new
        defaults = TaskDefaults(
            task_type=task_type,
            scope=scope,
            parameters=json.dumps(parameters),
            updated_at=datetime.utcnow()
        )
        session.add(defaults)

    await session.commit()
    return {"status": "success", "task_type": task_type, "scope": scope}


@router.delete("/defaults/{task_type}")
async def delete_task_defaults(task_type: str, scope: str = "global", session: AsyncSession = Depends(get_db_session)):
    """
    Delete user default parameters for a task type.

    Args:
        task_type: The task type (text-to-image, image-to-image, etc.)
        scope: The scope for defaults ("global" or specific scope like "chat-xyz")
    """
    from database import TaskDefaults

    result = await session.execute(
        select(TaskDefaults).where(
            TaskDefaults.task_type == task_type,
            TaskDefaults.scope == scope
        )
    )
    defaults = result.scalar_one_or_none()

    if defaults:
        await session.delete(defaults)
        await session.commit()

    return {"status": "success", "task_type": task_type, "scope": scope}


@router.post("/forever/register")
async def register_forever_mode(
    generator_instance_id: str = Query(..., description="Unique ID of the generator instance (tab)"),
    backend_name: str = Query(..., description="Name of the backend to generate with"),
    max_concurrency: int = Query(0, description="Maximum concurrent jobs for this client (0 = unlimited)"),
    tool_id: Optional[str] = Query(None, description="Full tool id (telemetry only)"),
):
    """
    Register a client for continuous generation (forever mode).

    When registered, the backend will request work from this client via WebSocket
    whenever it has capacity, using round-robin fairness across all registered clients.
    """
    from generation_queue import get_generation_queue
    queue = get_generation_queue()
    await queue.register_forever_mode(generator_instance_id, backend_name, max_concurrency)

    from telemetry import get_telemetry_client
    from pipeline_telemetry import tool_identity_props
    get_telemetry_client().track("forever_mode_used", {
        "toolRef": tool_identity_props(tool_id).get("toolRef"),
        "action": "started",
    }, category="generation")

    return {"status": "registered", "generator_instance_id": generator_instance_id, "backend_name": backend_name, "max_concurrency": max_concurrency}


@router.post("/forever/unregister")
async def unregister_forever_mode(
    generator_instance_id: str = Query(..., description="Unique ID of the generator instance (tab)"),
    backend_name: str = Query(..., description="Name of the backend"),
    tool_id: Optional[str] = Query(None, description="Full tool id (telemetry only)"),
):
    """
    Unregister a client from continuous generation (forever mode).
    """
    from generation_queue import get_generation_queue
    queue = get_generation_queue()
    await queue.unregister_forever_mode(generator_instance_id, backend_name)

    from telemetry import get_telemetry_client
    from pipeline_telemetry import tool_identity_props
    get_telemetry_client().track("forever_mode_used", {
        "toolRef": tool_identity_props(tool_id).get("toolRef"),
        "action": "stopped",
    }, category="generation")

    return {"status": "unregistered", "generator_instance_id": generator_instance_id, "backend_name": backend_name}


class PromptWarmPoolUpdateRequest(BaseModel):
    generator_instance_id: str
    tool_id: str
    prompt: str
    instructions: Optional[str] = None
    model: Optional[str] = None
    is_video: bool = False
    is_audio: bool = False
    input_image_count: int = 0
    # Whether an audio track is attached (audio-conditioned video). Part of the
    # warmed snapshot: it changes the enhancement, so a pool warmed without it
    # must not be served to a submit with it.
    audio_conditioned: bool = False
    prompt_sources_signature: str = ""
    # How many enhanced variants to keep warm. Client authority - it's the one
    # that knows the forever-mode concurrency it's driving toward. 0 clears
    # the pool for this instance without waiting for unregister/TTL.
    concurrency: int = 0
    # The tool's project, so the project's AI model override applies.
    project_id: Optional[int] = None
    # The selected LoRAs, so warmed prompts use their trigger words and notes.
    loras: List[Dict[str, Any]] = Field(default_factory=list)


@router.post("/prompt-warm-pool/update")
async def update_prompt_warm_pool(request: PromptWarmPoolUpdateRequest):
    """Fire-and-forget: keep `concurrency` LLM-enhanced variants of this prompt
    warm for this generator instance, so generate-forever submits can pick up
    an already-enhanced prompt with zero added latency.

    Returns immediately - the actual LLM work happens in server-owned
    background tasks, never on this request's connection. Scoped to the
    generator instance's forever-mode registration; only meaningful while that
    registration is active (see GenerationQueue's prompt warm pool docs).
    """
    from generation_queue import get_generation_queue
    from lora_notes import lora_context_for

    queue = get_generation_queue()
    profile_id = get_current_profile()
    await queue.update_prompt_warm_pool(
        request.generator_instance_id,
        lora_context=await lora_context_for(request.tool_id, {"loras": request.loras}, profile_id),
        tool_id=request.tool_id,
        prompt=request.prompt,
        instructions=request.instructions,
        model=request.model,
        is_video=request.is_video,
        is_audio=request.is_audio,
        input_image_count=request.input_image_count,
        audio_conditioned=request.audio_conditioned,
        prompt_sources_signature=request.prompt_sources_signature,
        concurrency=request.concurrency,
        profile_id=profile_id,
        project_id=request.project_id,
    )
    return {"status": "ok"}


@router.post("/cancel-queued")
async def cancel_queued_jobs(
    generator_instance_id: str = Query(..., description="Unique ID of the generator instance (tab)")
):
    """
    Cancel all queued jobs for a specific generator instance.
    Useful for cleaning up stale jobs when reconnecting.
    """
    from generation_queue import get_generation_queue
    queue = get_generation_queue()
    cancelled_count = await queue.cancel_queued_jobs_for_instance(generator_instance_id)
    return {"status": "success", "cancelled_count": cancelled_count, "generator_instance_id": generator_instance_id}


class ToolHopRequest(BaseModel):
    """Request body for config-for-tool-hop endpoint."""
    target_tool_id: str
    prompt: str = ""
    negative_prompt: str = ""
    input_images: List[dict] = []  # [{path, filename, hash, mediaId, width, height}]
    current_loras: List[dict] = []  # [{lora, weight, enabled}]
    duration: Optional[float] = None


@router.post("/config-for-tool-hop")
async def get_config_for_tool_hop(request: ToolHopRequest):
    """
    Get generation config for hopping from one tool to another.

    Transfers prompt, negative_prompt, input_images, and exact-matched loras.
    Sampling parameters (steps, cfg, sampler, etc.) are NOT transferred -
    the target tool should use its own defaults.
    """
    settings = get_settings()
    from providers import ProviderRegistry

    registry = ProviderRegistry.get_instance()

    # Get target tool to access its available LoRAs
    target_tool_descriptor = None
    available_loras = []

    if request.target_tool_id and ':' in request.target_tool_id:
        result = registry.get_tool(request.target_tool_id)
        if result:
            _, target_tool_descriptor = result
            # Get LoRAs from the tool's parameter_schema
            loras_schema = target_tool_descriptor.parameter_schema.get('properties', {}).get('loras', {})
            path_enum = loras_schema.get('items', {}).get('properties', {}).get('path', {}).get('enum', [])
            name_enum = loras_schema.get('items', {}).get('properties', {}).get('name', {}).get('enum', [])
            available_loras = [
                {'path': path, 'name': name_enum[i] if i < len(name_enum) else path}
                for i, path in enumerate(path_enum)
            ]

    if not target_tool_descriptor:
        raise HTTPException(status_code=404, detail=f"Target tool not found: {request.target_tool_id}")

    # Filter enabled loras and fuzzy match them to target tool's available loras
    enabled_loras = [
        {'lora': l['lora'], 'weight': l.get('weight', 1.0)}
        for l in request.current_loras
        if l.get('enabled', True) and l.get('lora')
    ]

    matched_loras = []
    if enabled_loras and available_loras:
        matched_loras = exact_match_loras(enabled_loras, available_loras)
        log.info(f"Tool hop: exact matched {len(enabled_loras)} source loras to {len(matched_loras)} target loras")
    else:
        log.info(f"Tool hop: no loras to match (enabled: {len(enabled_loras)}, available: {len(available_loras)})")

    return {
        "prompt": request.prompt,
        "negative_prompt": request.negative_prompt,
        "input_images": request.input_images,
        "matched_loras": matched_loras,
        **({"duration": request.duration} if (
            request.duration is not None
            and "duration" in target_tool_descriptor.parameter_schema.get("properties", {})
        ) else {}),
    }


@router.post("/reproduce/{media_id}", response_model=GenerationJobResponse)
async def reproduce_generation(
    media_id: int,
    generator_instance_id: str = Query(..., description="Unique ID of the generator instance (tab)"),
    new_seed: bool = Query(False, description="Use a new random seed instead of original"),
    session: AsyncSession = Depends(get_db_session),
):
    """
    Reproduce a generation from a media item's stored metadata.

    Queues a new job with the same parameters used to generate the original.
    Optionally uses a new random seed.

    Args:
        media_id: ID of the media item to reproduce
        generator_instance_id: Unique ID for the generator tab/instance
        new_seed: If true, use -1 (random) for seed instead of original

    Returns:
        The created generation job
    """
    from generation_queue import get_generation_queue, GenerationRequest

    # Get the media item
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id)
    )
    media = result.scalar_one_or_none()

    if not media:
        raise HTTPException(status_code=404, detail="Asset not found")

    if not media.generation_metadata:
        raise HTTPException(
            status_code=400,
            detail="Asset has no generation metadata - cannot reproduce"
        )

    # Parse the generation metadata
    try:
        meta = json.loads(media.generation_metadata) if isinstance(media.generation_metadata, str) else media.generation_metadata
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid generation metadata format")

    # Extract required fields
    task_type = meta.get("task_type")
    if not task_type:
        raise HTTPException(status_code=400, detail="Missing task_type in metadata")

    generator_name = meta.get("generator")
    model_name = meta.get("model")
    prompt = meta.get("prompt", "")
    negative_prompt = meta.get("negative_prompt", "")
    parameters = meta.get("parameters", {})

    # Find a matching generator config
    settings = get_settings()
    generator_config = None
    for gen in settings.generators:
        if gen.name == generator_name:
            generator_config = gen
            break

    if not generator_config:
        # Try to find any generator that has this model
        for gen in settings.generators:
            if gen.get_model_by_name(model_name):
                generator_config = gen
                break

    if not generator_config:
        raise HTTPException(
            status_code=400,
            detail=f"No configured generator found for model '{model_name}'"
        )

    # Build the generation request
    # Handle seed
    seed = parameters.get("seed", -1)
    if new_seed:
        seed = -1

    # Create the job request
    queue = get_generation_queue()

    request = GenerationRequest(
        generator_name=generator_config.name,
        backend_name=generator_config.name,
        model_name=model_name,
        task_type=task_type,
        parameters=json.dumps({
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "width": parameters.get("width", 1024),
            "height": parameters.get("height", 1024),
            "steps": parameters.get("steps", 30),
            "cfg": parameters.get("cfg", 7.5),
            "seed": seed,
            "sampler": parameters.get("sampler", "euler"),
            "scheduler": parameters.get("scheduler", "simple"),
            # Pass through any other parameters
            **{k: v for k, v in parameters.items() if k not in [
                "width", "height", "steps", "cfg", "seed", "sampler",
                "scheduler", "generation_time"
            ]}
        }),
        generator_instance_id=generator_instance_id,
        source_media_id=media_id,  # Link back to original for lineage
    )

    job = await queue.add_job(request)

    # Broadcast the job to the UI
    await ws_manager.broadcast("generation_started", {
        "job": {
            "id": job.id,
            "task_type": task_type,
            "model_name": model_name,
            "status": "queued",
            "generator_instance_id": generator_instance_id,
            "reproduced_from": media_id,
        }
    })

    return GenerationJobResponse(
        id=job.id,
        task_type=task_type,
        model_name=model_name,
        status=job.status,
        created_at=job.created_at.isoformat() if job.created_at else None,
        generator_instance_id=generator_instance_id,
    )
