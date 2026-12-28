"""
Generation queue system for managing image generation jobs.
"""

import os
import json
import time
import asyncio
import functools
import weakref
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Callable
from sqlalchemy import delete, select, update, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import Asset, GenerationJob, MediaItem, ChatItem, ControlFlag, MediaLineage
from database_registry import get_database_registry
from utils.schema_media import coerce_media_ref
from utils.background_tasks import clear_auto_delete_for_media, generation_input_media_ids
from utils.lineage import (
    build_inherited_lineage_trace, decode_metadata, existing_media_ids, propagate_tool_lineage,
    record_lineage_from_inputs, scrub_lineage,
)
from generation_metadata import (
    BATCH_KEYS, build_generation_metadata, build_parameters, compact_job_parameters, result_inputs,
)
from core.profile_context import get_current_profile, set_current_profile, set_thread_profile, ProfileScope
from core.logging import get_logger
from providers import ProviderRegistry
from generation_scheduler import get_scheduler
import job_sizing
import start_frame_crops
from sizing import SIZING_PARAM
import app_dirs
from config_version import get_config_version_manager
from prompt_rewrite import ExecutionPrompts, rules_for
from pathlib import Path
from PIL import Image
import math
import uuid


log = get_logger(__name__)

MAX_DISCONNECT_RETRIES = 2  # Three execution attempts, including the first.

FAILED_JOB_RETENTION = timedelta(hours=1)
CANCELLED_JOB_RETENTION = timedelta(minutes=5)
TERMINAL_JOB_CLEANUP_INTERVAL_SECONDS = 60


def _scrubbed_batch_parameters(raw_params: Optional[str]) -> str:
    """Return a JSON string with user prompt/input params scrubbed while keeping
    internal batch settlement metadata needed by queued completion handlers."""
    kept: Dict[str, Any] = {"_scrubbed": True}
    if raw_params:
        try:
            parsed = json.loads(raw_params)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            for k in BATCH_KEYS:
                if k in parsed and parsed[k] is not None:
                    kept[k] = parsed[k]
    return json.dumps(kept, separators=(",", ":"))


def scrub_batch_output(job: GenerationJob) -> bool:
    """Keep a completed slot for settlement without retaining its deleted output."""
    params = _scrubbed_batch_parameters(job.parameters)
    changed = any(v is not None for v in (
        job.result_media_id, job.result_media_ids, job.result_asset_id, job.error
    )) or job.parameters != params
    job.result_media_id = job.result_media_ids = job.result_asset_id = job.error = None
    job.parameters = params
    return changed


def batch_pending_settlement(anchor: GenerationJob) -> bool | None:
    """Legacy batches have no recorded settlement state."""
    try:
        params = json.loads(anchor.parameters)
    except (TypeError, ValueError):
        return None
    if isinstance(params, dict) and "_batch_pending_settlement" in params:
        return bool(params["_batch_pending_settlement"])
    return None


async def _finish_batch_settlement(session, first_job):
    # A child's status commits before its completion handler runs. Close that
    # window and remove any slots scrubbed during the handler in one write.
    await session.execute(
        update(GenerationJob)
        .where(GenerationJob.id == first_job.id, func.json_valid(GenerationJob.parameters))
        .values(parameters=func.json_set(GenerationJob.parameters, '$._batch_pending_settlement', 0))
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        delete(GenerationJob).where(
            GenerationJob.batch_id == first_job.batch_id,
            GenerationJob.status == "completed",
            GenerationJob.result_media_id.is_(None),
            GenerationJob.result_media_ids.is_(None),
            GenerationJob.result_asset_id.is_(None),
            func.json_extract(func.iif(func.json_valid(GenerationJob.parameters),
                                       GenerationJob.parameters, '{}'), '$._scrubbed') == 1,
        ).execution_options(synchronize_session=False)
    )
    await session.commit()


def _scrub_cancelled_job_parameters(job: GenerationJob) -> str:
    """Scrub user prompts/inputs from a cancelled job's parameters.

    For the first job of an active batch (carrying ``batch_total``), keep only
    the minimal non-prompt batch settlement keys until the batch settles.
    """
    if job.output_disposition == "ephemeral":
        params = decode_metadata(job.parameters)
        return json.dumps({"_scrubbed": True, "_ephemeral_run_id": params.get("_ephemeral_run_id")})
    if job.batch_id and job.batch_total is not None:
        return _scrubbed_batch_parameters(job.parameters)
    return '{"_scrubbed":true}'


def _discard_unrepeatable_inputs(job: GenerationJob) -> dict:
    # Terminal failures cannot be retried with the substituted prompt.
    if decode_metadata(job.parameters).get("_requires_prompt"):
        return {"parameters": _scrub_cancelled_job_parameters(job)}
    return {}


async def _conditional_scrub_job_parameters(
    session: AsyncSession,
    job: GenerationJob,
    scrubbed: str,
) -> bool:
    """Atomically scrub a failed/cancelled job's parameters only if the DB row
    still matches the terminal snapshot read earlier (so a concurrent retry
    that transitions the row back to queued cannot be overwritten)."""
    if job.status not in ('failed', 'cancelled'):
        return False
    original_parameters = job.parameters
    if original_parameters == scrubbed:
        return False
    params_match = (
        GenerationJob.parameters.is_(None)
        if original_parameters is None
        else GenerationJob.parameters == original_parameters
    )
    completed_match = (
        GenerationJob.completed_at.is_(None)
        if job.completed_at is None
        else GenerationJob.completed_at == job.completed_at
    )
    result = await session.execute(
        update(GenerationJob)
        .where(
            GenerationJob.id == job.id,
            GenerationJob.status == job.status,
            params_match,
            completed_match,
        )
        .values(parameters=scrubbed)
        .execution_options(synchronize_session=False)
    )
    return (result.rowcount or 0) > 0


PENDING_REQUEST_TTL = 30  # seconds — generous for WS→frontend→HTTP roundtrip
# An expired reservation is remembered this long, so a client that answers late
# (reading a Fluent prompt or enhancing it can take minutes) is still served
# instead of being turned away with its slot lost.
EXPIRED_RESERVATION_MEMORY = 15 * 60  # seconds

# Prompt warm pool: how long a generator instance's "keep N enhanced variants
# warm" intent survives without a refresh ping before it's treated as
# abandoned. Mirrors PENDING_REQUEST_TTL's self-healing role — the primary
# teardown paths are explicit (forever-mode unregister, WS disconnect), this
# is only the backstop for a client that vanishes without either.
PROMPT_WARM_POOL_TTL = 30  # seconds
PROMPT_WARM_POOL_MAX_CONCURRENCY = 8  # sane ceiling regardless of client input


def _uploaded_mask(value) -> Path | None:
    """Only private mask uploads are disposable. A tool can also take a real file."""
    if not isinstance(value, str) or not value:
        return None
    from config import get_settings
    try:
        resolved = Path(value).resolve(strict=False)
        resolved.relative_to(Path(get_settings().get_upload_directory()).resolve(strict=False))
    except (ValueError, OSError, RuntimeError):
        return None
    return resolved if resolved.name.startswith("mask_") else None


def resolve_recorded_seed(requested_seed, actual_seed):
    """Prefer the provider's actual seed, but fall back when it is absent."""
    return actual_seed if actual_seed is not None else requested_seed


_REMOTE_OUTPUT_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm",
    ".mp3", ".wav", ".flac", ".json", ".txt",
}


def preserve_remote_output_suffix(output_path: str, metadata: Dict[str, Any]) -> str:
    """Use the validated extension carried by an STP primary asset ID."""
    output_asset_id = metadata.get("_output_asset_id")
    if not isinstance(output_asset_id, str):
        return output_path
    remote_suffix = Path(output_asset_id).suffix.lower()
    if remote_suffix not in _REMOTE_OUTPUT_SUFFIXES:
        return output_path
    return str(Path(output_path).with_suffix(remote_suffix))


async def projected_job_parameters(session, jobs, media=()) -> dict[int, str]:
    """Recover completed requests in a batch, reusing joined result metadata.

    A chain points result_media_id at the final filter. Its original generation
    still owns the recipe and is first in result_media_ids. If all original
    outputs were deleted, never substitute another tool's recipe.
    """
    from utils.sql_chunks import sql_in_chunks

    projected = {}
    pending = {}
    for job in jobs:
        projected[job.id] = job.parameters
        if job.status != "completed" or not job.parameters or '"_result_keys"' not in job.parameters:
            continue
        params = decode_metadata(job.parameters)
        keys = params.get("_result_keys")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            continue  # Legacy requests may contain the marker text in a prompt.
        del params["_result_keys"]
        try:
            ids = json.loads(job.result_media_ids or "[]")
        except (TypeError, ValueError):
            ids = []
        if not isinstance(ids, list) or (ids and type(ids[0]) is not int):
            ids = []
        pending[job.id] = (ids[0] if ids else None, params, keys)
    metadata = {m.id: m.generation_metadata for m in media if m is not None}
    missing = {mid for mid, _, _ in pending.values() if mid is not None and mid not in metadata}
    for chunk in sql_in_chunks(missing):
        rows = await session.execute(
            select(MediaItem.id, MediaItem.generation_metadata).where(MediaItem.id.in_(chunk))
        )
        metadata.update(rows.all())
    for job_id, (mid, params, keys) in pending.items():
        inputs = result_inputs(decode_metadata(metadata.get(mid)))
        params.update({key: inputs[key] for key in keys if key in inputs})
        projected[job_id] = json.dumps(params)
    return projected


async def generation_job_detail(session, job: GenerationJob, asset: Asset | None) -> dict:
    payload = generation_job_payload(job, asset)
    payload["parameters"] = (await projected_job_parameters(session, [job]))[job.id]
    return payload


def generation_job_payload(job: GenerationJob, asset: Asset | None = None) -> dict:
    """Project canonical Asset expiration onto generation-job responses."""
    payload = job.to_dict()
    expires_at = (
        asset.expires_at.isoformat() if asset and asset.expires_at else None
    )
    payload["expires_at"] = expires_at
    # Keep the old response name during the API transition. The value is still
    # projected from Asset.expires_at; GenerationJob.auto_delete_at is inert.
    payload["auto_delete_at"] = expires_at
    return payload


def visible_job_conditions():
    """WHERE clauses selecting jobs whose result is still user-visible.

    Requires the query to outerjoin MediaItem on result_media_id and Asset on
    result_asset_id. Shared by job listing and history counting so the two can
    never disagree about which jobs exist.

    Excludes completed jobs whose media row is deleted or gone, completed jobs
    with a NULL result_media_id (ghosts from an older deletion path), durable
    Asset results whose Asset root is no longer active, and internal one-shot
    flow-as-tool jobs (stamped with _ephemeral_run_id in their params).
    """
    from sqlalchemy import or_, and_

    return [
        or_(
            # Include jobs without a result_media_id that aren't completed
            # (queued / assigned / processing / failed legitimately have no result)
            and_(
                GenerationJob.result_media_id.is_(None),
                GenerationJob.status != 'completed',
            ),
            # Include jobs where media exists (id is not null from the join) and is not deleted
            and_(
                MediaItem.id.isnot(None),
                MediaItem.deleted_at.is_(None),
                or_(
                    # Durable Tool results exist only while their
                    # Asset root is active. Retained Media is not a
                    # second Tool View result identity.
                    and_(
                        GenerationJob.result_asset_id.is_not(None),
                        Asset.id.is_not(None),
                        Asset.state == 'active',
                        Asset.deleted_at.is_(None),
                    ),
                    # Provisional context/container results can be
                    # shown before their final Asset is committed.
                    and_(
                        GenerationJob.result_asset_id.is_(None),
                        GenerationJob.output_disposition != 'asset',
                    ),
                ),
            ),
        ),
        func.json_extract(GenerationJob.parameters, '$._ephemeral_run_id').is_(None),
    ]


def completed_before_condition(completed_before: datetime, completed_before_id: Optional[int]):
    """Keyset condition: completed strictly before (completed_at, id) descending."""
    from sqlalchemy import or_, and_

    if completed_before_id is None:
        return GenerationJob.completed_at < completed_before
    return or_(
        GenerationJob.completed_at < completed_before,
        and_(
            GenerationJob.completed_at == completed_before,
            GenerationJob.id < completed_before_id,
        ),
    )


def feed_scope_condition(feed_scope: str):
    """Jobs of one tool tab, whichever client started them. Instance ids are
    tool-<scope> or tool-<scope>@@<client>."""
    from sqlalchemy import or_

    prefix = f"tool-{feed_scope}"
    return or_(
        GenerationJob.generator_instance_id == prefix,
        GenerationJob.generator_instance_id.startswith(f"{prefix}@@", autoescape=True),
    )


def compute_size_from_image(image_path: str, megapixels: float, step: int = 64) -> tuple[int, int]:
    """Compute output size from input image aspect ratio and target megapixels.

    Args:
        image_path: Path to the input image
        megapixels: Target megapixels for output
        step: Round dimensions to this value (default 64 for most models, use 16 for video)

    Returns:
        Tuple of (width, height) rounded to nearest step
    """
    from utils.image_ops import open_oriented
    with open_oriented(image_path) as img:
        src_width, src_height = img.size

    aspect_ratio = src_width / src_height
    target_pixels = megapixels * 1_000_000

    # Calculate dimensions that maintain aspect ratio and hit target megapixels
    width = math.sqrt(target_pixels * aspect_ratio)
    height = width / aspect_ratio

    # Round to nearest step
    width = round(width / step) * step
    height = round(height / step) * step

    # Ensure minimum dimensions
    min_dim = step * 4
    width = max(min_dim, int(width))
    height = max(min_dim, int(height))

    return width, height


def parse_duration(duration_str: str) -> Optional[timedelta]:
    """
    Parse duration string into timedelta.

    Args:
        duration_str: Duration string like "1h", "24h", "3d", "7d", "never"

    Returns:
        timedelta object or None if "never"
    """
    if not duration_str or duration_str == "never":
        return None

    # Extract number and unit
    try:
        if duration_str.endswith('m'):
            return timedelta(minutes=int(duration_str[:-1]))
        elif duration_str.endswith('h'):
            return timedelta(hours=int(duration_str[:-1]))
        elif duration_str.endswith('d'):
            return timedelta(days=int(duration_str[:-1]))
        else:
            # Default to hours if no unit specified
            return timedelta(hours=int(duration_str))
    except (ValueError, IndexError):
        return None


def _compute_generated_file_metadata(output_path: str, is_video: bool, is_audio: bool, generation_metadata: Optional[str]) -> dict:
    """Blocking metadata extraction for a just-generated file: hash, dimensions/duration
    (ffprobe for video, PIL for images), and embedded EXIF/PNG generation metadata.

    Must be called via asyncio.to_thread/run_in_executor - never awaited directly on the
    event loop, since ffprobe subprocess calls and whole-file hashing can take seconds.

    DIAGNOSTIC INSTRUMENTATION (2026-07-06): logs are temporary, added to pin down an
    8-30s stall reported opening the slideshow during heavy generate-forever. Remove once
    confirmed/fixed.
    """
    import hashlib
    import subprocess
    import time as _time
    from exif_extractor import extract_stimma_metadata

    file_path = Path(output_path)
    _t_start = _time.time()

    _t_hash0 = _time.time()
    sha256 = hashlib.sha256()
    with open(output_path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):  # 64KB chunks for speed
            sha256.update(chunk)
    file_hash = sha256.hexdigest()
    _hash_ms = (_time.time() - _t_hash0) * 1000
    if _hash_ms > 200:
        log.warning(f"SLOWTRACE_METADATA: hashing {output_path} took {_hash_ms:.0f}ms")

    duration = None
    has_alpha = None
    audio_sample_rate = None
    audio_channels = None
    audio_bit_depth = None
    audio_bitrate = None
    audio_codec = None
    if is_audio:
        # Audio has no visual dimensions but has audio-specific metadata.
        # Use the same extractor the scan/ingestion path uses so generated
        # audio is a first-class media item (duration + codec + waveform
        # thumbnail) exactly like imported library audio.
        width, height = 0, 0
        _t_audio0 = _time.time()
        try:
            from media_scanner import get_audio_metadata
            audio_meta = get_audio_metadata(file_path)
            duration = audio_meta.get('duration')
            audio_sample_rate = audio_meta.get('sample_rate')
            audio_channels = audio_meta.get('channels')
            audio_bit_depth = audio_meta.get('bit_depth')
            audio_bitrate = audio_meta.get('bitrate')
            audio_codec = audio_meta.get('codec')
        except Exception as e:
            log.warning(f"Failed to extract audio metadata from {output_path}: {e}")
        has_alpha = False
        _audio_ms = (_time.time() - _t_audio0) * 1000
        if _audio_ms > 200:
            log.warning(f"SLOWTRACE_METADATA: audio metadata {output_path} took {_audio_ms:.0f}ms")
    elif is_video:
        # Use ffprobe for video dimensions and duration
        _t_ffprobe0 = _time.time()
        try:
            result = subprocess.run(
                ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                 '-show_entries', 'stream=width,height,duration', '-of', 'csv=p=0', output_path],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0 and result.stdout.strip():
                parts = result.stdout.strip().split(',')
                width, height = int(parts[0]), int(parts[1])
                # Duration may be in stream or format - try stream first
                if len(parts) > 2 and parts[2]:
                    try:
                        duration = float(parts[2])
                    except (ValueError, IndexError):
                        pass
            else:
                width, height = 0, 0

            # If duration not in stream, try format duration
            if duration is None:
                result = subprocess.run(
                    ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                     '-of', 'csv=p=0', output_path],
                    capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0 and result.stdout.strip():
                    try:
                        duration = float(result.stdout.strip())
                    except ValueError:
                        pass
        except Exception:
            width, height = 0, 0
        has_alpha = False
        _ffprobe_ms = (_time.time() - _t_ffprobe0) * 1000
        if _ffprobe_ms > 200:
            log.warning(f"SLOWTRACE_METADATA: ffprobe {output_path} took {_ffprobe_ms:.0f}ms")
    else:
        # Use PIL for image dimensions
        _t_pil0 = _time.time()
        try:
            from utils.image_ops import open_oriented, has_alpha_channel
            with open_oriented(output_path) as img:
                width, height = img.size
                has_alpha = has_alpha_channel(img)
        except Exception:
            width, height = 0, 0
        _pil_ms = (_time.time() - _t_pil0) * 1000
        if _pil_ms > 200:
            log.warning(f"SLOWTRACE_METADATA: PIL decode {output_path} took {_pil_ms:.0f}ms")

    megapixels = (width * height) / 1_000_000

    # For images, extract generation metadata from embedded EXIF/PNG chunks
    # (Videos pass generation_metadata directly since it can't be embedded)
    if not is_video and generation_metadata is None:
        _t_exif0 = _time.time()
        try:
            generation_metadata = extract_stimma_metadata(file_path)
        except Exception as e:
            log.warning(f"Failed to extract stimma metadata from {output_path}: {e}")
        _exif_ms = (_time.time() - _t_exif0) * 1000
        if _exif_ms > 200:
            log.warning(f"SLOWTRACE_METADATA: EXIF extract {output_path} took {_exif_ms:.0f}ms")

    _total_ms = (_time.time() - _t_start) * 1000
    log.info(f"SLOWTRACE_METADATA_TOTAL: {output_path} thread-side metadata computation took {_total_ms:.0f}ms")

    return {
        'file_hash': file_hash,
        'width': width,
        'height': height,
        'has_alpha': has_alpha,
        'duration': duration,
        'audio_sample_rate': audio_sample_rate,
        'audio_channels': audio_channels,
        'audio_bit_depth': audio_bit_depth,
        'audio_bitrate': audio_bitrate,
        'audio_codec': audio_codec,
        'megapixels': megapixels,
        'generation_metadata': generation_metadata,
    }


class GenerationQueue:
    """Manages the generation job queue."""

    def __init__(self):
        self.scheduler = get_scheduler()
        self._workers_running = False
        self._worker_tasks = []
        self._finalize_tasks = set()  # detached post-processing tails (keep refs)
        # generator_instance_id -> count of jobs whose GPU work is done but whose
        # post-processing tail is still running. These are NOT occupying a GPU,
        # so they must not count against a forever-mode client's concurrency.
        self._finalizing_per_client: Dict[str, int] = {}
        self._websocket_manager = None
        # Forever mode: track clients that want continuous work
        # backend_name -> generator_instance_id -> max_concurrency (0 = unlimited)
        self._forever_mode_clients: Dict[str, Dict[str, int]] = {}
        # Transient provider activity for agent stall detection, scoped by profile.
        self._job_progress_at: Dict[tuple[str, int], float] = {}
        self._executing_jobs: set[tuple[str, int]] = set()
        self._dispatch_guards = weakref.WeakValueDictionary()
        self._disconnect_retry_lock = asyncio.Lock()
        # Workers run in this process. Never serialize the original execution text.
        self._prompts: dict[tuple[str, int, datetime], ExecutionPrompts] = {}
        # Track last served client per backend for round-robin fairness
        self._last_served_client: Dict[str, str] = {}
        # Track pending work requests per backend (timestamps for TTL-based self-healing)
        self._pending_work_requests: Dict[str, List[float]] = {}
        # Track pending work requests per client (timestamps for TTL-based self-healing)
        self._pending_work_requests_per_client: Dict[str, List[float]] = {}
        # Strong references to scheduled forever-mode refills.
        self._refill_tasks: set = set()
        self._refills_closed = False
        # Single-use capabilities for frontend-driven forever work. A submit
        # must claim the exact request that caused it; counters alone cannot
        # prevent two renderers from answering one request.
        self._work_reservations: Dict[str, Dict[str, Any]] = {}
        # Reservations that outlived PENDING_REQUEST_TTL unanswered. Their slot
        # stopped counting as pending, but the client may still be working on
        # them; a late claim is served if the client still has room.
        self._expired_reservations: Dict[str, Dict[str, Any]] = {}
        # Lock to protect forever mode slot filling from concurrent access
        self._forever_mode_lock = asyncio.Lock()
        # Event to wake workers immediately when a job is submitted
        self._job_submitted_event = asyncio.Event()
        # (profile_id, batch_id) -> lock serializing batch settlement, so
        # concurrent finalizers agree on one output set.
        self._batch_locks: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()
        self._pending_batch_responses: set[tuple[str, str]] = set()

        # Prompt warm pool: server-owned, in-memory-only pre-enhancement of
        # generate-forever prompts. Scoped exactly to a generator instance's
        # forever-mode lifecycle (never persisted, never survives a restart).
        # generator_instance_id -> desired {tool_id, prompt, instructions, model,
        # is_video, is_audio, input_image_count, prompt_sources_signature,
        # concurrency, profile_id, updated_at}
        self._prompt_warm_intent: Dict[str, Dict[str, Any]] = {}
        # generator_instance_id -> list of ready preload dicts (shape matches
        # what prompt_pipeline._validated_prompt_preload expects)
        self._prompt_warm_ready: Dict[str, List[Dict[str, Any]]] = {}
        # generator_instance_id -> set of in-flight refill asyncio.Tasks
        self._prompt_warm_tasks: Dict[str, set] = {}

    def _get_db(self, profile_id: str = None):
        """Get database for the specified profile or current profile."""
        if profile_id is None:
            profile_id = get_current_profile()
        return get_database_registry().get_database(profile_id)

    def _get_all_jobs_dbs(self) -> List[tuple]:
        """
        Get all profile databases for worker polling.

        Returns:
            List of (profile_id, Database) tuples for all active profiles
        """
        registry = get_database_registry()
        profiles = registry.list_profiles()
        return [(p['id'], registry.get_database(p['id'])) for p in profiles]

    def set_websocket_manager(self, ws_manager):
        """Set the WebSocket manager for broadcasting events."""
        self._websocket_manager = ws_manager

    def get_websocket_manager(self):
        """Get the WebSocket manager (None until the app wires it)."""
        return self._websocket_manager

    def _prune_expired_pending(self):
        """Remove pending request timestamps older than PENDING_REQUEST_TTL.

        This self-heals counters when the frontend drops a work request
        without ever calling the submit API or sending a decline message.
        """
        now = time.monotonic()
        for reservation_id, reservation in list(self._work_reservations.items()):
            if now - reservation['created_at'] >= PENDING_REQUEST_TTL:
                self._work_reservations.pop(reservation_id, None)
                self._expired_reservations[reservation_id] = reservation
        for reservation_id, reservation in list(self._expired_reservations.items()):
            if now - reservation['created_at'] >= EXPIRED_RESERVATION_MEMORY:
                self._expired_reservations.pop(reservation_id, None)
        for key in list(self._pending_work_requests):
            before = len(self._pending_work_requests[key])
            self._pending_work_requests[key] = [
                t for t in self._pending_work_requests[key]
                if now - t < PENDING_REQUEST_TTL
            ]
            expired = before - len(self._pending_work_requests[key])
            if expired > 0:
                log.warning(f"Forever mode: expired {expired} stale pending request(s) for backend {key}")
        for key in list(self._pending_work_requests_per_client):
            before = len(self._pending_work_requests_per_client[key])
            self._pending_work_requests_per_client[key] = [
                t for t in self._pending_work_requests_per_client[key]
                if now - t < PENDING_REQUEST_TTL
            ]
            expired = before - len(self._pending_work_requests_per_client[key])
            if expired > 0:
                log.warning(f"Forever mode: expired {expired} stale pending request(s) for client {key}")

    async def register_forever_mode(self, generator_instance_id: str, backend_name: str, max_concurrency: int = 0):
        """Register a client as wanting continuous work.

        Args:
            generator_instance_id: Unique ID of the generator instance
            backend_name: Name of the backend to generate with
            max_concurrency: Maximum concurrent jobs for this client (0 = unlimited)
        """
        if backend_name not in self._forever_mode_clients:
            self._forever_mode_clients[backend_name] = {}
        self._forever_mode_clients[backend_name][generator_instance_id] = max_concurrency
        log.info(f"Forever mode: registered {generator_instance_id} for backend {backend_name} (max_concurrency={max_concurrency})")
        # Immediately try to fill all available slots
        await self._fill_available_slots(backend_name)

    async def generator_instance_connected(self, generator_instance_id: str) -> None:
        """Retry dispatch after the instance-to-socket registration is visible.

        HTTP forever registration and WebSocket registration use independent
        connections, so either can arrive first during reconnect.
        """
        for backend_name, clients in list(self._forever_mode_clients.items()):
            if generator_instance_id in clients:
                await self._fill_available_slots(backend_name)

    async def unregister_forever_mode(self, generator_instance_id: str, backend_name: str):
        """Unregister a client from continuous work."""
        if backend_name in self._forever_mode_clients:
            self._forever_mode_clients[backend_name].pop(generator_instance_id, None)
            # Release exactly this client's reservations on this backend.
            self._release_client_reservations(generator_instance_id, backend_name)
            log.info(f"Forever mode: unregistered {generator_instance_id} from backend {backend_name}")
        # Forever mode is the only thing that authorizes the prompt warm pool to
        # exist - stopping it (for any backend) tears the pool down immediately.
        self.teardown_prompt_warm_pool(generator_instance_id)

    async def cleanup_disconnected_client(
        self,
        generator_instance_id: str,
        *,
        still_abandoned: Optional[Callable[[], bool]] = None,
    ):
        """
        Clean up when a generator instance disconnects.
        - Unregister from all backends' forever mode
        - Cancel all queued jobs for this instance across all profile databases
        - Offer the released forever-mode slots to the clients still connected

        ``still_abandoned`` reports whether the instance is still without an
        owner. When the page re-registers the same instance on a newer
        connection, this (older) cleanup must not touch the new session: it
        stops, and it never cancels jobs submitted after it began.
        """
        if still_abandoned is None:
            still_abandoned = lambda: True  # noqa: E731
        if not still_abandoned():
            log.info(f"Skipping cleanup for re-registered client: {generator_instance_id}")
            return
        log.info(f"Cleaning up disconnected client: {generator_instance_id}")
        disconnected_at = datetime.utcnow()

        # Unregister from all backends' forever mode and release pending request reservations
        # Release exactly this client's reservations, per backend; other
        # clients' outstanding requests on the same backends are untouched.
        released_backends = self._release_client_reservations(generator_instance_id)
        for backend_name in list(self._forever_mode_clients.keys()):
            if generator_instance_id in self._forever_mode_clients[backend_name]:
                self._forever_mode_clients[backend_name].pop(generator_instance_id, None)
                released_backends.add(backend_name)
                log.info(f"Forever mode: unregistered {generator_instance_id} from backend {backend_name} (disconnect)")
        self._pending_work_requests_per_client.pop(generator_instance_id, None)

        # Cancel the queued jobs this connection left behind. Jobs created
        # after the disconnect belong to whichever session owns the ID now.
        await self.cancel_queued_jobs_for_instance(
            generator_instance_id,
            error_message='Client disconnected',
            created_before=disconnected_at,
        )

        # A dropped connection means there's no one left to consume warm prompts
        # or refresh the intent - tear it down rather than let it idle to TTL.
        if still_abandoned():
            self.teardown_prompt_warm_pool(generator_instance_id)

        # The departed client's slots are free; offer them to the others. This
        # runs as its own task: cleanup can be reached from a path that already
        # holds the scheduler lock, and must never re-enter it synchronously.
        for backend_name in sorted(released_backends):
            if backend_name in self._forever_mode_clients:
                self._schedule_refill(backend_name)

    # --- Prompt warm pool ---------------------------------------------------
    #
    # Server-owned replacement for client-driven speculative prompt-enhancement
    # preloading. Exists ONLY while a generator instance's forever-mode
    # registration is live (see unregister_forever_mode/cleanup_disconnected_client
    # above for the two explicit teardown paths; _prompt_warm_pool_stale below is
    # the TTL backstop for a client that vanishes without either). Never
    # persisted - a fresh process always starts with an empty pool.

    _PROMPT_WARM_INTENT_FIELDS = (
        'tool_id', 'prompt', 'instructions', 'model', 'is_video', 'is_audio',
        'input_image_count', 'audio_conditioned', 'prompt_sources_signature', 'profile_id',
        'project_id', 'lora_context_signature',
    )

    def _prompt_warm_pool_stale(self, generator_instance_id: str) -> bool:
        intent = self._prompt_warm_intent.get(generator_instance_id)
        if not intent:
            return True
        return (time.monotonic() - intent['updated_at']) > PROMPT_WARM_POOL_TTL

    async def update_prompt_warm_pool(
        self,
        generator_instance_id: str,
        *,
        tool_id: str,
        prompt: str,
        instructions: Optional[str],
        model: Optional[str],
        is_video: bool,
        is_audio: bool,
        input_image_count: int,
        audio_conditioned: bool,
        prompt_sources_signature: str,
        concurrency: int,
        profile_id: str,
        project_id: Optional[int] = None,
        lora_context: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Set/refresh what should be kept warm for this generator instance.

        Fire-and-forget from the caller's perspective: bookkeeping only, then
        spawns background refill tasks and returns immediately without ever
        waiting on an LLM call. If the prompt/settings changed since the last
        call, whatever was warming for the old signature is discarded - that's
        by design, matching generate-forever's "throw away stale LLM work"
        contract.
        """
        from lora_notes import lora_context_signature

        concurrency = max(0, min(concurrency, PROMPT_WARM_POOL_MAX_CONCURRENCY))
        # profile_id is part of the comparable snapshot, not just bookkeeping:
        # GenerationQueue is a process-wide singleton serving multiple profiles,
        # and entries warmed under one profile's DB/wildcards/segments must
        # never be served to a submit under a different profile.
        new_snapshot = {
            'tool_id': tool_id, 'prompt': prompt, 'instructions': instructions,
            'model': model, 'is_video': is_video, 'is_audio': is_audio,
            'input_image_count': input_image_count,
            'audio_conditioned': audio_conditioned,
            'prompt_sources_signature': prompt_sources_signature,
            'profile_id': profile_id,
            # The project's AI model override shapes the enhancement.
            'project_id': project_id,
            # So do the selected LoRAs' trigger words and notes.
            'lora_context_signature': lora_context_signature(lora_context),
        }
        existing = self._prompt_warm_intent.get(generator_instance_id)
        if existing and existing.get('kind') == 'fluent' and concurrency <= 0:
            # The client clears enhance warming while a Fluent prompt runs (and keeps
            # clearing on its heartbeat): that's not this pool's to clear.
            return
        existing_snapshot = (
            {k: existing[k] for k in self._PROMPT_WARM_INTENT_FIELDS}
            if existing and existing.get('kind', 'enhance') == 'enhance' else None
        )
        if existing_snapshot != new_snapshot:
            self._cancel_prompt_warm_tasks(generator_instance_id)
            self._drop_prompt_warm_ready(generator_instance_id)

        self._prompt_warm_intent[generator_instance_id] = {
            **new_snapshot,
            'lora_context': lora_context or [],
            'concurrency': concurrency,
            'updated_at': time.monotonic(),
        }

        if concurrency <= 0:
            self.teardown_prompt_warm_pool(generator_instance_id)
            return

        self._top_up_prompt_warm_pool(generator_instance_id)

    def _cancel_prompt_warm_tasks(self, generator_instance_id: str) -> None:
        tasks = self._prompt_warm_tasks.pop(generator_instance_id, None)
        if not tasks:
            return
        for task in tasks:
            task.cancel()

    def _top_up_prompt_warm_pool(self, generator_instance_id: str) -> None:
        intent = self._prompt_warm_intent.get(generator_instance_id)
        if not intent:
            return
        ready = self._prompt_warm_ready.setdefault(generator_instance_id, [])
        tasks = self._prompt_warm_tasks.setdefault(generator_instance_id, set())
        if intent.get('kind') == 'fluent':
            # One refill at a time, drawing everything missing in one batch: the draws
            # share each judge pass. It loops until the pool is full.
            needed = 1 if not tasks and intent['concurrency'] > len(ready) else 0
            refill = self._refill_fluent_draws
        else:
            needed = intent['concurrency'] - len(ready) - len(tasks)
            refill = self._refill_prompt_warm_pool
        for _ in range(max(0, needed)):
            task = asyncio.create_task(refill(generator_instance_id, intent))
            tasks.add(task)

            def _on_refill_done(t, gid=generator_instance_id):
                self._prompt_warm_tasks.get(gid, set()).discard(t)

            task.add_done_callback(_on_refill_done)

    async def _refill_prompt_warm_pool(self, generator_instance_id: str, intent: Dict[str, Any]) -> None:
        """Background task body: enhance one variant and append it if the
        intent hasn't moved on since this task started."""
        try:
            from prompt_pipeline import (
                _improve_with_verbatim_protection,
                _profile_wildcards_and_segments,
                resolve_wildcards_for_llm,
            )
            wildcards, segments = _profile_wildcards_and_segments(intent['profile_id'])
            processed_prompt = resolve_wildcards_for_llm(intent['prompt'], wildcards, segments)
            db = self._get_db(intent['profile_id'])
            improved_prompt = await _improve_with_verbatim_protection(
                db,
                processed_prompt,
                instructions=intent['instructions'],
                model=intent['model'],
                is_video=intent['is_video'],
                is_audio=intent['is_audio'],
                input_image_count=intent['input_image_count'],
                audio_conditioned=intent['audio_conditioned'],
                media_id=None,
                h3_task=None,
                h3_duration=None,
                h3_media_ids=None,
                h3_reference_manifest=None,
                h3_generate_audio=True,
                project_id=intent.get('project_id'),
                lora_context=intent.get('lora_context'),
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"Prompt warm pool: refill failed for {generator_instance_id}: {e}")
            return

        current = self._prompt_warm_intent.get(generator_instance_id)
        current_snapshot = (
            {k: current[k] for k in self._PROMPT_WARM_INTENT_FIELDS} if current else None
        )
        target_snapshot = {k: intent[k] for k in self._PROMPT_WARM_INTENT_FIELDS}
        if current_snapshot != target_snapshot:
            # Prompt changed while this was in flight - discard (accepted waste).
            return

        self._prompt_warm_ready.setdefault(generator_instance_id, []).append({
            'originalPrompt': intent['prompt'],
            'processedPrompt': processed_prompt,
            'promptSourcesSignature': intent['prompt_sources_signature'],
            'loraContextSignature': intent['lora_context_signature'],
            'instructions': intent['instructions'],
            'model': intent['model'],
            'isVideo': intent['is_video'],
            'isAudio': intent['is_audio'],
            'inputImageCount': intent['input_image_count'],
            'audioConditioned': intent['audio_conditioned'],
            'improvedPrompt': improved_prompt,
        })

    def consume_prompt_warm_pool(self, generator_instance_id: str) -> Optional[Dict[str, Any]]:
        """Pop one ready pre-enhanced prompt for this instance, if any, and
        trigger a refill to replace it. Returns None on miss/stale - callers
        must fall back to synchronous enhancement, same as when no client
        preload exists at all (no regression versus today's behavior).
        """
        intent = self._prompt_warm_intent.get(generator_instance_id)
        if intent and intent.get('kind') == 'fluent':
            return None  # a Fluent pool holds draws, never enhanced prompts
        if self._prompt_warm_pool_stale(generator_instance_id):
            self.teardown_prompt_warm_pool(generator_instance_id)
            return None
        ready = self._prompt_warm_ready.get(generator_instance_id)
        if not ready:
            return None
        # A successful consume proves the session is still live even if the
        # client hasn't sent an explicit update ping recently (e.g. a steady
        # forever-mode run with an unchanging prompt) - refresh the TTL clock
        # so an actively-used pool never expires out from under itself.
        self._prompt_warm_intent[generator_instance_id]['updated_at'] = time.monotonic()
        entry = ready.pop(0)
        self._top_up_prompt_warm_pool(generator_instance_id)
        return entry

    # --- Fluent hot draws ------------------------------------------------------
    #
    # The same pool, holding finished Fluent draws (drawn, judged and, when the submit
    # asks, improved) instead of enhanced prompts, so a forever-mode submit waits on
    # neither the fix judge nor the improver. Its intent is set by the forever submits
    # themselves: each one names exactly what it draws (the prepared program, pins,
    # fixed values, edits, settings) and what its improved text depends on as a
    # signature. A draw is served only to a submit with the same signature; any
    # other signature tosses the pool and refills it for the new one. It lives and
    # dies with the forever-mode registration like the enhance pool (no TTL: a long
    # video job between submits must not cost the pool).

    def _forever_slots(self, generator_instance_id: str) -> int:
        """This instance's forever-mode slots across backends (0: not registered)."""
        slots = [clients[generator_instance_id] for clients in self._forever_mode_clients.values()
                 if generator_instance_id in clients]
        if not slots:
            return 0
        if any(not n for n in slots):  # 0 is unlimited
            return PROMPT_WARM_POOL_MAX_CONCURRENCY
        return max(1, min(max(slots), PROMPT_WARM_POOL_MAX_CONCURRENCY))

    def take_fluent_draw(self, generator_instance_id: str, signature: str,
                         spec: Callable[[], Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """A ready draw for this forever submit if one was made for exactly this
        signature, else None (the caller draws inline). Either way the pool is kept
        filled for this signature. `spec()` gives what realize_and_fix_many needs (entry,
        pins, edits, chosen, profile_id, project_id), or for Direct the prompt it fills
        ("direct"); it's called only when the signature is new. Never blocks."""
        slots = self._forever_slots(generator_instance_id)
        if slots <= 0:
            return None
        intent = self._prompt_warm_intent.get(generator_instance_id)
        if not intent or intent.get('kind') != 'fluent' or intent['signature'] != signature:
            self._cancel_prompt_warm_tasks(generator_instance_id)
            intent = {'kind': 'fluent', 'signature': signature, 'spec': spec()}
            self._prompt_warm_intent[generator_instance_id] = intent
            self._drop_prompt_warm_ready(generator_instance_id)
        intent['concurrency'] = slots
        intent['updated_at'] = time.monotonic()
        ready = self._prompt_warm_ready.setdefault(generator_instance_id, [])
        hot = ready.pop(0) if ready else None
        self._top_up_prompt_warm_pool(generator_instance_id)
        return hot

    async def _refill_fluent_draws(self, generator_instance_id: str, intent: Dict[str, Any]) -> None:
        """Background task body: draw and judge what the pool is missing, all in one
        batch, until it's full or its intent has moved on (then the work is dropped).
        When the intent carries the improver's arguments (spec "improve"), each draw is
        also improved before it joins the pool, so a submit that takes it calls no model."""
        from prompt_programs.fix import await_judge, realize_and_fix_many
        from prompt_programs.fluent import attach_writer, count_draw
        from prompt_programs.program import draw_seed

        spec = intent['spec']
        # Direct's fills (spec "direct": the prompt) share the pool: lists and saved
        # wildcards drawn by code, no judge.
        direct = spec.get('direct') is not None
        if not direct:
            # Its draws wait for the judge like a submit's (this task is cancelled with the pool).
            spec_profile_id = spec.get('profile_id')
            if spec_profile_id:
                with ProfileScope(spec_profile_id):
                    await await_judge(spec['entry'], project_id=spec.get('project_id'))
            else:
                await await_judge(spec['entry'], project_id=spec.get('project_id'))
        while self._prompt_warm_intent.get(generator_instance_id) is intent:
            missing = intent['concurrency'] - len(self._prompt_warm_ready.get(generator_instance_id, []))
            if missing <= 0:
                return
            # Fresh seeds, exactly as a submit without a draw seed gets.
            seeds = [draw_seed() for _ in range(missing)]
            try:
                if direct:
                    from prompt_pipeline import _profile_wildcards_and_segments, draw_marked
                    sources = _profile_wildcards_and_segments(spec.get('profile_id'))
                    made = [draw_marked(spec['direct'], *sources) for _ in seeds]
                else:
                    attach_writer(spec['entry'], spec.get('profile_id'))
                    made = await asyncio.to_thread(
                        realize_and_fix_many, spec['entry'], seeds=seeds, pins=spec.get('pins'),
                        edits=spec.get('edits'), chosen=spec.get('chosen'),
                        profile_id=spec.get('profile_id'), project_id=spec.get('project_id'),
                        variety=spec.get('variety'))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning(f"Fluent hot draws: refill failed for {generator_instance_id}: {e}")
                return
            if self._prompt_warm_intent.get(generator_instance_id) is not intent:
                return  # the program, pins or settings changed meanwhile: drop it
            if direct:
                good = [{'filled': text, 'spans': [list(sp) for sp in spans]} for text, spans in made]
            else:
                good = [{'result': m[0], 'fix': m[1], 'seed': s} for s, m in zip(seeds, made) if not isinstance(m, Exception)]
            if not good:
                return  # nothing draws (a pin nothing satisfies): submits say why inline
            for hot in good:
                if spec.get('improve') is not None:
                    if not await self._improve_fluent_draw(generator_instance_id, hot, spec):
                        return  # bound Fluent session ended: stop without buffering stale draws
                if self._prompt_warm_intent.get(generator_instance_id) is not intent:
                    return  # moved on while this one was being improved: drop it
                if spec.get('improve') is not None:
                    from prompt_programs import session as fluent_session
                    imp = spec['improve']
                    b_scope = fluent_session.normalize_scope_key(
                        imp.get('scope_key') or (imp.get('prompt_options') or {}).get('fluentScopeKey')
                    )
                    b_sid = imp.get('session_id')
                    if b_scope and b_sid and not fluent_session.is_session_live_sync(
                        b_scope, b_sid, profile_id=spec.get('profile_id')
                    ):
                        return
                if not direct:
                    # A buffered draw counts toward its pools as it joins the buffer, so top-ups run
                    # ahead; a buffer dropped unshipped takes its counts back (_drop_prompt_warm_ready).
                    hot['counted'] = count_draw(spec['entry'], hot['result'], profile_id=spec.get('profile_id'),
                                                project_id=spec.get('project_id'), chosen=spec.get('chosen'),
                                                fix=hot['fix'])
                    hot['profile_id'] = spec.get('profile_id')
                self._prompt_warm_ready.setdefault(generator_instance_id, []).append(hot)

    async def _improve_fluent_draw(self, generator_instance_id: str, hot: Dict[str, Any],
                                   spec: Dict[str, Any]) -> bool:
        """The per-image improver on one pooled draw, as a submit would run it: sets the
        draw's "sent" prompt and "improve" record. A failure leaves the draw unimproved,
        and the submit that takes it improves it inline. Returns False only when the bound
        Fluent session has ended so the refill loop stops without buffering stale draws."""
        from prompt_pipeline import run_prompt_pipeline
        from prompt_programs import session as fluent_session
        from prompt_programs.program import spans_of

        improve_spec = spec['improve']
        prompt_options = improve_spec.get('prompt_options')
        settings = {k: v for k, v in improve_spec.items() if k != 'prompt_options'}
        bound_scope = fluent_session.normalize_scope_key(
            settings.get('scope_key') or (prompt_options or {}).get('fluentScopeKey')
        )
        bound_session_id = settings.get('session_id')
        if bound_scope and bound_session_id:
            if not await fluent_session.is_session_live(
                bound_scope, bound_session_id, profile_id=spec.get('profile_id')
            ):
                return False

        outcome: Dict[str, Any] = {}
        if 'filled' in hot:  # a Direct fill
            prompt, spans = hot['filled'], hot['spans']
        else:
            prompt, spans = hot['result'].prompt, spans_of(hot['result'])
        improved_ok = False
        sent = prompt
        try:
            sent = await run_prompt_pipeline(
                self._get_db(spec.get('profile_id')), prompt, prompt_options,
                fixed_spans=spans, outcome=outcome, **settings)
            improved_ok = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"Fluent hot draws: improving ahead failed for {generator_instance_id}: {e}")
        if bound_scope and bound_session_id:
            if outcome.get('reason') == 'the session ended' or not await fluent_session.is_session_live(
                bound_scope, bound_session_id, profile_id=spec.get('profile_id')
            ):
                return False
        if improved_ok:
            hot['sent'], hot['improve'] = sent, outcome
        return True

    def _drop_prompt_warm_ready(self, generator_instance_id: str) -> None:
        """Empty this instance's ready pool. A Fluent draw dropped there never ships, so the
        uses it counted toward its pools are taken back."""
        dropped = self._prompt_warm_ready.pop(generator_instance_id, None) or []
        self._prompt_warm_ready[generator_instance_id] = []
        if any(isinstance(hot, dict) and hot.get('counted') for hot in dropped):
            from prompt_programs.fluent import uncount
            for hot in dropped:
                if isinstance(hot, dict) and hot.get('counted'):
                    uncount(hot['counted'], profile_id=hot.get('profile_id'))

    def teardown_prompt_warm_pool(self, generator_instance_id: str) -> None:
        self._cancel_prompt_warm_tasks(generator_instance_id)
        self._drop_prompt_warm_ready(generator_instance_id)
        self._prompt_warm_ready.pop(generator_instance_id, None)
        self._prompt_warm_intent.pop(generator_instance_id, None)

    def _release_reservation(self, reservation_id: str) -> Optional[dict]:
        """Drop one reservation and exactly the pending entries it created."""
        reservation = self._work_reservations.pop(reservation_id, None)
        if reservation is None:
            return None
        created_at = reservation['created_at']
        for timestamps in (
            self._pending_work_requests.get(reservation['backend_name']),
            self._pending_work_requests_per_client.get(reservation['generator_instance_id']),
        ):
            # Entries are matched by value, never by position, so releasing
            # one client's request can't erase another client's. A missing
            # value was already consumed by a legacy count-based path.
            if timestamps and created_at in timestamps:
                timestamps.remove(created_at)
        return reservation

    def _release_client_reservations(
        self, generator_instance_id: str, backend_name: Optional[str] = None
    ) -> set:
        """Release a client's outstanding reservations (one backend, or all).

        Returns the backends that had a reservation released.
        """
        released = set()
        for reservation_id, reservation in list(self._work_reservations.items()):
            if reservation['generator_instance_id'] != generator_instance_id:
                continue
            if backend_name is not None and reservation['backend_name'] != backend_name:
                continue
            self._release_reservation(reservation_id)
            released.add(reservation['backend_name'])
        for reservation_id, reservation in list(self._expired_reservations.items()):
            if reservation['generator_instance_id'] == generator_instance_id and (
                backend_name is None or reservation['backend_name'] == backend_name
            ):
                self._expired_reservations.pop(reservation_id, None)
        if not self._pending_work_requests_per_client.get(generator_instance_id, True):
            self._pending_work_requests_per_client.pop(generator_instance_id, None)
        return released

    def _release_oldest_owned_reservation(
        self, generator_instance_id: str, backend_name: str
    ) -> Optional[dict]:
        """Release the client's oldest reservation on a backend, if any.

        For callers that do not name a reservation (legacy declines and
        count-based submit consumption). Never touches another client's.
        """
        owned = [
            (reservation['created_at'], reservation_id)
            for reservation_id, reservation in self._work_reservations.items()
            if reservation['generator_instance_id'] == generator_instance_id
            and reservation['backend_name'] == backend_name
        ]
        if not owned:
            return None
        return self._release_reservation(min(owned)[1])

    def _schedule_refill(self, backend_name: str) -> None:
        """Refill a backend's forever-mode slots in a separate task.

        Refused once shutdown has begun, so nothing outlives stop_workers().
        """
        if self._refills_closed:
            return
        task = asyncio.create_task(self._fill_available_slots(backend_name))
        self._refill_tasks.add(task)
        task.add_done_callback(self._refill_tasks.discard)

    async def wait_for_scheduled_refills(self) -> None:
        """Wait for scheduled refills to finish (tests, shutdown)."""
        while self._refill_tasks:
            await asyncio.gather(*list(self._refill_tasks), return_exceptions=True)

    async def decline_work_request(self, generator_instance_id: str, backend_name: str):
        """Handle a client declining a work request (couldn't submit).

        Legacy clients decline without a reservation id: release this client's
        oldest reservation on this backend, never another client's entry.
        """
        self._release_oldest_owned_reservation(generator_instance_id, backend_name)
        log.debug(f"Forever mode: client {generator_instance_id} declined work for {backend_name}")
        # Re-fill to potentially assign the slot to another client or retry
        await self._fill_available_slots(backend_name)

    def _take_reservation(
        self, reservation_id: str, generator_instance_id: str, backend_name: str
    ) -> Optional[str]:
        """Consume one reservation owned by this client and backend.

        Returns 'live', 'expired' (it outlived PENDING_REQUEST_TTL, so its slot
        no longer counts as pending), or None when there is nothing to take.
        """
        def owned(reservation: Optional[dict]) -> bool:
            return bool(reservation) and (
                reservation['generator_instance_id'] == generator_instance_id
                and reservation['backend_name'] == backend_name
            )

        if owned(self._work_reservations.get(reservation_id)):
            self._release_reservation(reservation_id)
            return 'live'
        if owned(self._expired_reservations.get(reservation_id)):
            self._expired_reservations.pop(reservation_id, None)
            return 'expired'
        return None

    async def _client_has_room(self, generator_instance_id: str, backend_name: str) -> bool:
        """Whether a forever-mode client could be offered one more slot now."""
        def max_concurrency() -> Optional[int]:
            return self._forever_mode_clients.get(backend_name, {}).get(generator_instance_id)

        if max_concurrency() is None:
            return False
        free = await self._backend_free_slots(backend_name)
        if free is None or free <= 0:
            return False
        active = max(
            0,
            await self._get_client_active_jobs(generator_instance_id)
            - self._finalizing_per_client.get(generator_instance_id, 0),
        )
        # Forever mode may have stopped while we were counting.
        limit = max_concurrency()
        if limit is None:
            return False
        pending = len(self._pending_work_requests_per_client.get(generator_instance_id, []))
        return limit == 0 or active + pending < limit

    async def claim_work_reservation(
        self, reservation_id: str, generator_instance_id: str, backend_name: str
    ) -> bool:
        """Atomically consume one exact forever-mode work reservation.

        A reservation that expired while its client was still working on it
        (reading a Fluent prompt, or a slow enhance) is still honored when the
        client has room. Turning it away would lose the slot for good: nothing
        re-offers a slot whose request simply ran out of time.
        """
        async with self._forever_mode_lock:
            self._prune_expired_pending()
            taken = self._take_reservation(reservation_id, generator_instance_id, backend_name)
            if taken == 'expired':
                if await self._client_has_room(generator_instance_id, backend_name):
                    log.info(
                        f"Forever mode: honoring late claim from {generator_instance_id} "
                        f"for {backend_name} (reservation expired while it was being prepared)"
                    )
                    return True
                return False
            return taken == 'live'

    async def _release_for_refill(
        self, reservation_id: str, generator_instance_id: str, backend_name: str
    ) -> bool:
        """Drop a reservation the client won't use. True if its slot needs re-offering."""
        async with self._forever_mode_lock:
            self._prune_expired_pending()
            return self._take_reservation(
                reservation_id, generator_instance_id, backend_name
            ) is not None

    async def decline_work_reservation(
        self, reservation_id: str, generator_instance_id: str, backend_name: str
    ) -> bool:
        """Release one exact reservation and ask the scheduler to refill it.

        An expired one is refilled too: its slot was never re-offered.
        """
        released = await self._release_for_refill(
            reservation_id, generator_instance_id, backend_name
        )
        if released:
            await self._fill_available_slots(backend_name)
        return released

    async def release_undelivered_work_request(
        self, reservation_id: str, generator_instance_id: str, backend_name: str
    ) -> None:
        """A work request was queued but its socket closed before it was written.

        This covers a request stranded on a socket the page already replaced.
        Refill only when this call released the reservation: if the client
        already claimed it (the frame was written after all), or disconnect
        cleanup released it (and refilled in one batch), there is nothing to
        re-offer.
        """
        if await self._release_for_refill(reservation_id, generator_instance_id, backend_name):
            self._schedule_refill(backend_name)

    async def cancel_queued_jobs_for_instance(self, generator_instance_id: str,
                                               error_message: str = 'Cancelled - cleanup',
                                               created_before: Optional[datetime] = None) -> int:
        """
        Cancel all queued jobs for a specific generator instance across all profile databases.
        Returns the number of jobs cancelled.
        """
        total_cancelled = 0

        for profile_id, db in self._get_all_jobs_dbs():
            async with db.async_session_maker() as session:
                query = select(GenerationJob).where(
                    GenerationJob.generator_instance_id == generator_instance_id,
                    GenerationJob.status == 'queued'
                )
                if created_before is not None:
                    query = query.where(GenerationJob.created_at <= created_before)
                result = await session.execute(query)
                queued_jobs = result.scalars().all()

                if not queued_jobs:
                    continue

                log.info(f"Cancelling {len(queued_jobs)} queued jobs in profile {profile_id} for instance {generator_instance_id}")
                for job in queued_jobs:
                    job.status = 'cancelled'
                    job.error = error_message
                    job.completed_at = datetime.utcnow()
                    job.parameters = _scrub_cancelled_job_parameters(job)

                await session.commit()
                for job in queued_jobs:
                    self._prompts.pop((profile_id, job.id, job.created_at), None)
                total_cancelled += len(queued_jobs)

                # Broadcast cancellation events
                if self._websocket_manager:
                    with ProfileScope(profile_id):
                        for job in queued_jobs:
                            await self._websocket_manager.broadcast('generation_job_cancelled', {
                                'job': job.to_dict(),
                                'generator_instance_id': job.generator_instance_id,
            
                            })

                # Cancelled children count toward their batch's terminal total.
                batch_jobs = {job.batch_id: job for job in queued_jobs if job.batch_id}
                with ProfileScope(profile_id):
                    for job in batch_jobs.values():
                        try:
                            await self._handle_batch_job_completion(job, None, profile_id)
                        except Exception:
                            log.exception("batch settlement after cancel failed", batch_id=job.batch_id)

        return total_cancelled

    def _get_next_client(self, backend_name: str, clients_with_capacity: list) -> Optional[str]:
        """Round-robin through clients with available capacity for fairness."""
        if not clients_with_capacity:
            return None
        client_list = sorted(clients_with_capacity)  # Stable ordering
        last = self._last_served_client.get(backend_name)
        if last and last in client_list:
            idx = client_list.index(last)
            return client_list[(idx + 1) % len(client_list)]
        return client_list[0]

    async def _get_client_active_jobs(self, generator_instance_id: str) -> int:
        """Count active jobs (queued, assigned, or processing) for a specific client across all profiles."""
        total = 0
        for profile_id, db in self._get_all_jobs_dbs():
            async with db.async_session_maker() as session:
                result = await session.execute(
                    select(func.count(GenerationJob.id)).where(
                        GenerationJob.generator_instance_id == generator_instance_id,
                        GenerationJob.status.in_(['queued', 'assigned', 'processing'])
                    )
                )
                total += result.scalar() or 0
        return total

    def _get_clients_with_capacity(self, backend_name: str, client_active_jobs: dict,
                                     pending_snapshot: dict, requests_sent_this_call: dict,
                                     clients_dict: Optional[Dict[str, int]] = None) -> list:
        """
        Get list of clients that have available capacity for this backend.

        Args:
            backend_name: The backend name
            client_active_jobs: Dict of generator_instance_id -> active job count (snapshot from DB)
            pending_snapshot: Dict of generator_instance_id -> pending count at START of _fill_available_slots
                              (requests from PREVIOUS calls that haven't been fulfilled yet)
            requests_sent_this_call: Dict of generator_instance_id -> requests sent in THIS call

        Total in-flight = active_snapshot + pending_snapshot + sent_this_call
        - active_snapshot: jobs currently in DB (queued/assigned/processing)
        - pending_snapshot: requests sent by previous calls, not yet submitted as jobs
        - sent_this_call: requests we're sending in this call

        Returns:
            List of generator_instance_ids that can accept more work
        """
        clients_dict = clients_dict if clients_dict is not None else self._forever_mode_clients.get(backend_name, {})
        clients_with_capacity = []

        for client_id, max_concurrency in list(clients_dict.items()):
            active = client_active_jobs.get(client_id, 0)
            pending_prev = pending_snapshot.get(client_id, 0)
            sent_this_call = requests_sent_this_call.get(client_id, 0)
            total_in_flight = active + pending_prev + sent_this_call

            if max_concurrency == 0:  # Unlimited
                log.debug(f"Forever mode: client {client_id} unlimited (active={active}, pending_prev={pending_prev}, sent_this_call={sent_this_call})")
                clients_with_capacity.append(client_id)
            elif total_in_flight < max_concurrency:
                log.debug(f"Forever mode: client {client_id} has capacity ({total_in_flight}/{max_concurrency}, active={active}, pending_prev={pending_prev}, sent_this_call={sent_this_call})")
                clients_with_capacity.append(client_id)
            else:
                log.debug(f"Forever mode: client {client_id} at capacity ({total_in_flight}/{max_concurrency}, active={active}, pending_prev={pending_prev}, sent_this_call={sent_this_call})")

        return clients_with_capacity

    async def _backend_free_slots(self, backend_name: str) -> Optional[int]:
        """Slots on a backend that nothing occupies, queues for, or has been
        offered yet. None when the backend isn't registered."""
        from backend_registry import get_backend_registry

        backends = await get_backend_registry().list_backends()
        backend_state = backends.get(backend_name)
        if not backend_state:
            return None

        # Count queued jobs across ALL profile databases for this backend
        queued_count = 0
        for profile_id, db in self._get_all_jobs_dbs():
            async with db.async_session_maker() as session:
                result = await session.execute(
                    select(func.count(GenerationJob.id)).where(
                        GenerationJob.backend_name == backend_name,
                        GenerationJob.status == 'queued'
                    )
                )
                queued_count += result.scalar() or 0

        pending = len(self._pending_work_requests.get(backend_name, []))
        free = backend_state['max_concurrent'] - backend_state['current_jobs'] - pending - queued_count
        log.debug(f"Forever mode: {backend_name}: max_concurrent={backend_state['max_concurrent']}, current_jobs={backend_state['current_jobs']}, pending={pending}, queued={queued_count}, free={free}")
        return free

    async def _fill_available_slots(self, backend_name: str):
        """Keep requesting work until all available slots are filled.

        Uses a lock to prevent race conditions when multiple calls happen
        concurrently (e.g., from job completion + registration at same time).

        Respects per-client max_concurrency limits - won't send work requests
        to clients that have reached their configured limit.
        """
        # Use lock to prevent concurrent slot filling which can cause
        # more work requests than available slots
        async with self._forever_mode_lock:
            # Prune expired pending requests (self-healing for dropped work requests)
            self._prune_expired_pending()

            # Snapshot client map up front: unregister/disconnect can mutate this dict
            # while we await DB queries and websocket broadcasts below.
            clients_dict_snapshot = dict(self._forever_mode_clients.get(backend_name, {}))
            if not clients_dict_snapshot:
                return

            # Calculate available capacity ONCE at the start
            # This avoids races where jobs get assigned during the loop
            backend_slots_to_fill = await self._backend_free_slots(backend_name)
            if backend_slots_to_fill is None or backend_slots_to_fill <= 0:
                return

            # Build a map of active jobs per client for capacity checking (snapshot from DB).
            # Subtract jobs that are still 'processing' in the DB only because their
            # post-processing tail hasn't finished — their GPU work is done, so they
            # don't occupy a slot and must not count against the client's concurrency.
            client_active_jobs = {}
            client_ids = list(clients_dict_snapshot.keys())
            for client_id in client_ids:
                db_active = await self._get_client_active_jobs(client_id)
                finalizing = self._finalizing_per_client.get(client_id, 0)
                client_active_jobs[client_id] = max(0, db_active - finalizing)

            # Capture pending snapshot at START (requests from PREVIOUS calls not yet fulfilled)
            # This must be captured BEFORE we send any new requests
            pending_snapshot = {
                client_id: len(self._pending_work_requests_per_client.get(client_id, []))
                for client_id in client_ids
            }

            # Track requests sent per client in THIS call
            requests_sent_this_call = {}

            # Send requests until either backend is full OR no clients have capacity
            requests_sent = 0
            while requests_sent < backend_slots_to_fill:
                # Check capacity using: active_snapshot + pending_snapshot + sent_this_call
                # - active_snapshot: jobs in DB
                # - pending_snapshot: requests from previous calls (captured at start, immutable)
                # - sent_this_call: requests we're sending now
                clients_with_capacity = self._get_clients_with_capacity(
                    backend_name, client_active_jobs, pending_snapshot, requests_sent_this_call,
                    clients_dict=clients_dict_snapshot
                )

                if not clients_with_capacity:
                    log.debug(f"Forever mode: no clients with capacity for {backend_name}, stopping after {requests_sent} requests")
                    break

                next_client = self._get_next_client(backend_name, clients_with_capacity)
                if not next_client or not self._websocket_manager:
                    break

                # Track this request in our local counter (for capacity checking within this call)
                requests_sent_this_call[next_client] = requests_sent_this_call.get(next_client, 0) + 1

                reservation_id = str(uuid.uuid4())
                # Also append timestamp to global pending lists (for other code paths)
                now = time.monotonic()
                self._pending_work_requests.setdefault(backend_name, []).append(now)
                self._pending_work_requests_per_client.setdefault(next_client, []).append(now)
                self._work_reservations[reservation_id] = {
                    'created_at': now,
                    'generator_instance_id': next_client,
                    'backend_name': backend_name,
                }

                log.debug(f"Forever mode: requesting work from {next_client} for {backend_name} ({requests_sent+1}/{backend_slots_to_fill}, sent_this_call={requests_sent_this_call[next_client]})")
                sent = await self._websocket_manager.send_to_generator_instance(
                    next_client,
                    'generation_request_work',
                    {
                        'generator_instance_id': next_client,
                        'backend_name': backend_name,
                        'reservation_id': reservation_id,
                    },
                    on_undelivered=functools.partial(
                        self.release_undelivered_work_request,
                        reservation_id, next_client, backend_name,
                    ),
                )
                if not sent:
                    self._work_reservations.pop(reservation_id, None)
                    self._pending_work_requests[backend_name].pop()
                    self._pending_work_requests_per_client[next_client].pop()
                    break
                self._last_served_client[backend_name] = next_client
                requests_sent += 1

    def _find_specific_media_id(self, params: dict, input_key: str) -> Optional[int]:
        """
        Find the most specific media_id for a given input key.

        Batch jobs set both:
        - input_media_id (generic, may be the input SET's ID)
        - {input_key}_media_id (specific to the individual item)

        We prefer the specific one to get the correct individual item lineage.
        """
        # First try the specific key (e.g., input_image_media_id, audio_file_media_id)
        specific_id = params.get(f'{input_key}_media_id')
        if specific_id is not None:
            return specific_id

        # Fall back to generic input_media_id
        return params.get('input_media_id')

    def _find_any_media_id(self, params: dict) -> Optional[int]:
        """
        Find any specific media_id in params, preferring specific keys over generic.

        Looks for keys ending in _media_id (excluding 'input_media_id') first,
        then falls back to input_media_id.
        """
        # Find all *_media_id keys except the generic one
        specific_keys = [k for k in params.keys()
                        if k.endswith('_media_id') and k != 'input_media_id']

        # Use first specific one found
        for key in specific_keys:
            value = params.get(key)
            if value is not None:
                return value

        # Fall back to generic
        return params.get('input_media_id')

    async def _resolve_lineage(self, params: dict, task_type: str, profile_id: str) -> dict:
        """
        Resolve input media IDs and build lineage data for a generation job.

        Returns dict with:
        - source_inputs: List of direct input references (media_id, file_path, role)
        - lineage_trace: Ordered references to the parents that contribute history
        """
        source_inputs = []
        lineage_trace = []

        async with self._get_db(profile_id).async_session_maker() as session:
            # --- input_images handling (image-to-image, image-to-video, upscale-image,
            #     inpaint, outpaint, text-to-video dual-mode, etc.) ---
            input_images = params.get('input_images', [])
            input_media_ids = params.get('input_media_ids', [])

            if input_images:
                # ControlNet: use original paths for lineage when preprocessor was applied
                original_paths = params.get('_original_input_paths', [])
                input_preprocessors = params.get('_input_preprocessors', [])
                input_preprocessor_params = params.get('_input_preprocessor_params', [])
                input_paint_layers = params.get('_input_paint_layers', [])
                input_extend_padding = params.get('_input_extend_padding', [])
                input_extend_bg_colors = params.get('_input_extend_bg_colors', [])
                input_scales = params.get('_input_scales', [])
                input_flips = params.get('_input_flips', [])
                input_crops = params.get('_input_crops', [])

                # Determine role names based on task type
                is_video_task = task_type in ('image-to-video', 'text-to-video')

                for i, path in enumerate(input_images):
                    # Use original path for lineage if available (controlnet preprocessing)
                    lineage_path = original_paths[i] if i < len(original_paths) else path
                    media_id = input_media_ids[i] if i < len(input_media_ids) else None

                    # When agent passes media IDs directly in input_images (as int
                    # or digit-string — LLM tool calls sometimes JSON-serialize
                    # ints as strings), use them as media_id and resolve the file
                    # path.
                    if media_id is None:
                        if isinstance(lineage_path, int) and not isinstance(lineage_path, bool):
                            media_id = lineage_path
                        elif isinstance(lineage_path, str) and lineage_path.isdigit():
                            media_id = int(lineage_path)
                        if media_id is not None:
                            resolved_path = await self._resolve_media_id_to_path(session, media_id)
                            lineage_path = resolved_path or str(media_id)

                    # Try to resolve file path to media ID if not provided
                    if media_id is None and lineage_path:
                        media_id = await self._resolve_path_to_media_id(session, lineage_path)

                    # A slot can remember a source that has since been
                    # permanently deleted (a cropped or prepared copy still
                    # runs); record it by file path only.
                    if media_id is not None and await session.get(MediaItem, media_id) is None:
                        media_id = None

                    # Assign role based on task type and position
                    if is_video_task:
                        role = "start_image" if i == 0 else "end_image"
                    else:
                        role = "input_image"

                    entry = {
                        "media_id": media_id,
                        "file_path": lineage_path,
                        "role": role
                    }
                    # Add preprocessor if applied to this image
                    preprocessor = input_preprocessors[i] if i < len(input_preprocessors) else None
                    if preprocessor:
                        entry["preprocessor"] = preprocessor
                        pp_params = input_preprocessor_params[i] if i < len(input_preprocessor_params) else None
                        if pp_params:
                            entry["preprocessor_params"] = pp_params
                    # Add paint layer if applied
                    paint_layer = input_paint_layers[i] if i < len(input_paint_layers) else None
                    if paint_layer:
                        entry["paint_layer"] = paint_layer
                    # Add extend padding if applied
                    extend_pad = input_extend_padding[i] if i < len(input_extend_padding) else None
                    if extend_pad:
                        entry["extend_padding"] = extend_pad
                    # Add extend background color if applied
                    extend_bg = input_extend_bg_colors[i] if i < len(input_extend_bg_colors) else None
                    if extend_bg:
                        entry["extend_bg_color"] = extend_bg
                    # Add scale if applied
                    scale = input_scales[i] if i < len(input_scales) else None
                    if scale:
                        entry["scale"] = scale
                    # Add flip/rotate if applied
                    flip = input_flips[i] if i < len(input_flips) else None
                    if flip:
                        entry["flip"] = flip
                    # Add crop if applied
                    crop = input_crops[i] if i < len(input_crops) else None
                    if crop:
                        entry["crop"] = crop
                    source_inputs.append(entry)

                    # Inherit lineage from all input images
                    if media_id:
                        parent_trace = await self._get_inherited_lineage(session, media_id)
                        lineage_trace = self._merge_lineage_traces(lineage_trace, parent_trace)

            # --- input_videos handling (video-to-video, video-stitch, video-extend, upscale-video) ---
            input_videos = params.get('input_videos', [])
            input_video_media_ids = params.get('input_video_media_ids', [])

            if input_videos:
                for i, path in enumerate(input_videos):
                    media_id = input_video_media_ids[i] if i < len(input_video_media_ids) else None

                    # Agents pass library media ids directly in input_videos (as
                    # int or digit-string) — same shape as input_images above.
                    # Use them as media_id and resolve the file path.
                    if media_id is None:
                        if isinstance(path, int) and not isinstance(path, bool):
                            media_id = path
                        elif isinstance(path, str) and path.isdigit():
                            media_id = int(path)
                        if media_id is not None:
                            resolved_path = await self._resolve_media_id_to_path(session, media_id)
                            path = resolved_path or str(media_id)

                    # Try to resolve file path to media ID if not provided
                    if media_id is None and path:
                        media_id = await self._resolve_path_to_media_id(session, path)
                    source_inputs.append({
                        "media_id": media_id,
                        "file_path": path,
                        "role": "input_video"
                    })

                    # Inherit lineage from all input videos
                    if media_id:
                        parent_trace = await self._get_inherited_lineage(session, media_id)
                        lineage_trace = self._merge_lineage_traces(lineage_trace, parent_trace)

        return {
            "source_inputs": source_inputs,
            "lineage_trace": lineage_trace
        }

    async def _resolve_path_to_media_id(self, session: AsyncSession, file_path: str) -> Optional[int]:
        """
        Try to find a MediaItem by file path.
        Falls back to filename matching for workspace copies.
        Returns the media ID if found, None otherwise.
        """
        if not file_path:
            return None
        if not isinstance(file_path, str):
            # A stray media id (int) reaching here would TypeError in
            # os.path.basename; treat it as its own answer.
            return file_path if isinstance(file_path, int) and not isinstance(file_path, bool) else None
        # Exact path match first
        result = await session.execute(
            select(MediaItem.id).where(MediaItem.file_path == file_path)
            .order_by(MediaItem.id.desc()).limit(1)
        )
        row = result.first()
        if row:
            return row[0]
        # Fallback: match by filename (handles workspace copies)
        basename = os.path.basename(file_path)
        if basename:
            result = await session.execute(
                select(MediaItem.id).where(
                    MediaItem.file_path.like(f'%/{basename}')
                ).order_by(MediaItem.id.desc()).limit(1)
            )
            row = result.first()
            if row:
                log.debug(f"Resolved workspace path '{basename}' to media_id {row[0]} via filename fallback")
                return row[0]
        return None

    async def _resolve_media_id_to_path(self, session: AsyncSession, media_id: int) -> Optional[str]:
        """
        Get file path for a media ID.
        Returns the file path if found, None otherwise.
        """
        if not media_id:
            return None
        result = await session.execute(
            select(MediaItem.file_path).where(MediaItem.id == media_id, MediaItem.deleted_at.is_(None), MediaItem.deletion_pending_at.is_(None))
        )
        row = result.first()
        return row[0] if row else None

    async def _resolve_media_ids_in_params(self, session: AsyncSession, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """
        Resolve any media IDs in the parameters dict to file paths.

        Accepts media IDs as either ``int`` or digit-only ``str`` — LLM tool
        calls sometimes JSON-serialize ints as strings (``input_images=["7658"]``)
        and the centralized resolver should treat both shapes the same so the
        provider always sees a real file path.

        This is needed for external providers that need file paths to upload,
        when the agent passes media IDs instead of paths.

        Keys checked: input_images, input_videos (arrays), mask (single)
        """
        # Keys that contain single values (file path or media ID)
        single_keys = {'mask'}
        # Keys that contain arrays
        array_keys = {'input_images', 'input_videos', 'input_audios'}

        processed = dict(parameters)
        processed.pop("_media_sidecars", None)
        bindings: Dict[str, Any] = {}
        from media_sidecars import companions_for_media
        from scalable_image_bundle import SCALABLE_INTERNAL_FORMATS

        async def bind(path, media_id):
            companions = [
                c for c in await companions_for_media(session, media_id, get_current_profile())
                if c.get("format") not in SCALABLE_INTERNAL_FORMATS
            ]
            if companions:
                bindings[path] = companions


        # Process single-value keys
        for key in single_keys:
            if key in parameters:
                value = parameters[key]
                media_id = coerce_media_ref(value)
                if media_id is not None:
                    path = await self._resolve_media_id_to_path(session, media_id)
                    if path:
                        processed[key] = path
                        await bind(path, media_id)
                        log.debug(f"Resolved {key} media_id {media_id} to path: {path}")
                    else:
                        log.warning(f"Could not resolve {key} media_id {media_id} to path")

        # Process array keys
        for key in array_keys:
            if key in parameters and isinstance(parameters[key], list):
                resolved = []
                for item in parameters[key]:
                    media_id = coerce_media_ref(item)
                    if media_id is not None:
                        path = await self._resolve_media_id_to_path(session, media_id)
                        if path:
                            resolved.append(path)
                            await bind(path, media_id)
                            log.debug(f"Resolved {key} media_id {media_id} to path: {path}")
                        else:
                            log.warning(f"Could not resolve {key} media_id {media_id} to path")
                    else:
                        resolved.append(item)
                processed[key] = resolved

        if bindings:
            processed["_media_sidecars"] = bindings
        return processed

    async def _resolve_nested_media_ids(
        self,
        session: AsyncSession,
        parameters: Dict[str, Any],
        schema: Optional[Dict[str, Any]],
        *,
        existing_sidecars: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Keep companion ownership while resolving library references to transport paths."""
        from utils.schema_media import map_media_leaves
        from media_sidecars import companions_for_media
        from scalable_image_bundle import SCALABLE_INTERNAL_FORMATS

        sanitized_params = {k: v for k, v in parameters.items() if k != "_media_sidecars"}
        bindings: Dict[str, Any] = {}
        for path_key, records in (existing_sidecars or {}).items():
            if not isinstance(records, list):
                continue
            filtered = [
                c for c in records
                if isinstance(c, dict) and c.get("format") not in SCALABLE_INTERNAL_FORMATS
            ]
            if filtered:
                bindings[path_key] = filtered

        async def resolve(value, _leaf, path):
            media_id = coerce_media_ref(value)
            if media_id is None:
                return value
            resolved = await self._resolve_media_id_to_path(session, media_id)
            if not resolved:
                raise ValueError(f"Media {media_id} is unavailable")
            if resolved:
                companions = [
                    c for c in await companions_for_media(session, media_id, get_current_profile())
                    if c.get("format") not in SCALABLE_INTERNAL_FORMATS
                ]
                if companions:
                    bindings[resolved] = companions
            return resolved or value

        processed = await map_media_leaves(sanitized_params, schema, resolve)
        # Top-level media pickers (any name: the schema's `x-control` says it's
        # media) take library ids the same way, as ints or digit strings.
        from utils.schema_media import PICKER_KINDS
        for name, prop in ((schema or {}).get("properties") or {}).items():
            if not isinstance(prop, dict) or prop.get("x-media") is not None:
                continue
            if prop.get("x-control") not in PICKER_KINDS or name not in processed:
                continue
            value = processed[name]
            if isinstance(value, list):
                processed[name] = [await resolve(v, prop, (name, i)) for i, v in enumerate(value)]
            elif value is not None:
                processed[name] = await resolve(value, prop, (name,))
        if bindings:
            processed["_media_sidecars"] = bindings
        return processed

    async def _nested_lineage(self, params: dict, schema: Optional[Dict[str, Any]], profile_id: str) -> dict:
        """Lineage for `x-media` leaves. Ids come from ``<param>_media_ids`` (positional by
        leaf order), else from the value itself, else a path lookup."""
        from utils.schema_media import iter_media_leaves, lineage_id_key

        source_inputs: list = []
        lineage_trace: list = []
        leaves = list(iter_media_leaves(params, schema))
        if not leaves:
            return {"source_inputs": source_inputs, "lineage_trace": lineage_trace}
        seen: Dict[str, int] = {}
        async with self._get_db(profile_id).async_session_maker() as session:
            for path, value, _leaf in leaves:
                name = str(path[0])
                position = seen.get(name, 0)
                seen[name] = position + 1
                ids = params.get(lineage_id_key(name))
                media_id = ids[position] if isinstance(ids, list) and position < len(ids) else None
                media_id = coerce_media_ref(media_id)
                file_path = value if isinstance(value, str) and coerce_media_ref(value) is None else None
                if media_id is None:
                    media_id = coerce_media_ref(value)
                if media_id is None and file_path:
                    media_id = await self._resolve_path_to_media_id(session, file_path)
                if file_path is None and media_id is not None:
                    file_path = await self._resolve_media_id_to_path(session, media_id)
                # "keyframes" → role "keyframe"; one role per structured param.
                role = name[:-1] if name.endswith("s") else name
                source_inputs.append({"media_id": media_id, "file_path": file_path, "role": role})
                if media_id:
                    parent_trace = await self._get_inherited_lineage(session, media_id)
                    lineage_trace = self._merge_lineage_traces(lineage_trace, parent_trace)
        return {"source_inputs": source_inputs, "lineage_trace": lineage_trace}

    # Task types that create composite/container media - these don't transform media
    # and shouldn't be included in inherited lineage traces.
    # See utils/query_builder.py for COMPOSITE_FORMATS (stimmaset.json, stimmagrid.json)
    COMPOSITE_TASK_TYPES = {'set-creation', 'batch-output', 'grid-creation'}

    async def _get_inherited_lineage(self, session: AsyncSession, parent_media_id: int) -> list:
        """Grouping operations are inputs but not generation steps."""
        parent = await session.get(MediaItem, parent_media_id)
        if not parent:
            return []
        trace = build_inherited_lineage_trace(parent)
        return [] if trace[0]["task_type"] in self.COMPOSITE_TASK_TYPES else trace

    @staticmethod
    def _merge_lineage_traces(existing: list, new: list) -> list:
        """Merge two lineage traces, deduplicating by media_id while preserving order."""
        seen = {entry.get('media_id') for entry in existing if entry.get('media_id')}
        merged = list(existing)
        for entry in new:
            mid = entry.get('media_id')
            if mid and mid not in seen:
                seen.add(mid)
                merged.append(entry)
            elif not mid:
                merged.append(entry)
        return merged

    async def _record_lineage(self, media_id: int, source_inputs: list, task_type: str, session: AsyncSession):
        """
        Record lineage relationships in the media_lineage table.

        Uses the provided session - caller is responsible for commit.
        If lineage already exists for this media_id, it is replaced.

        Args:
            media_id: The newly created media item ID
            source_inputs: List of source input dicts with media_id, file_path, role
            task_type: The task type that created this media
            session: Database session to use (caller commits)
        """
        await record_lineage_from_inputs(session, media_id, source_inputs, task_type)

    async def _apply_auto_markers(
        self,
        media_id: int,
        marker_ids: List[int],
        profile_id: str
    ) -> None:
        """Apply auto-markers to a newly generated media item.

        Args:
            media_id: The media item to apply markers to
            marker_ids: List of marker IDs to apply
            profile_id: Profile database to use
        """
        if not marker_ids:
            return

        from database import AssetMarker, MediaMarker

        async with self._get_db(profile_id).async_session_maker() as session:
            from asset_association_service import asset_for_media, clear_asset_expiration

            asset = await asset_for_media(session, media_id)
            for marker_id in marker_ids:
                if asset is not None:
                    existing = await session.scalar(
                        select(AssetMarker).where(
                            AssetMarker.asset_id == asset.id,
                            AssetMarker.marker_id == marker_id,
                            AssetMarker.deleted_at.is_(None),
                        )
                    )
                    if existing is None:
                        session.add(
                            AssetMarker(
                                asset_id=asset.id,
                                marker_id=marker_id,
                                source="auto",
                            )
                        )
                else:
                    # Pre-disposition staging only. Promotion consumes this row
                    # into AssetMarker; bare Media never exposes it as curation.
                    existing = await session.scalar(
                        select(MediaMarker).where(
                            MediaMarker.media_id == media_id,
                            MediaMarker.marker_id == marker_id,
                        )
                    )
                    if existing is None:
                        session.add(
                            MediaMarker(
                                media_id=media_id,
                                marker_id=marker_id,
                                source="auto",
                            )
                        )

            if asset is not None:
                await clear_asset_expiration(session, asset.id)

            try:
                await session.commit()
                log.info(f"Applied {len(marker_ids)} auto-markers to media {media_id}")

                if asset is not None and self._websocket_manager:
                    from asset_association_service import (
                        broadcast_asset_organization_updated,
                    )

                    await broadcast_asset_organization_updated(
                        session,
                        [asset.id],
                        self._websocket_manager,
                        fields=("markers", "expires_at"),
                    )
            except IntegrityError as e:
                log.warning(f"Failed to apply auto-markers to media {media_id}: {e}")
                await session.rollback()

    def _resolve_backend_info(self, tool_id: Optional[str], backend_name: Optional[str],
                              generator_name: str) -> tuple:
        """Resolve backend_name and generator_type from tool_id or generator_name.

        Returns:
            (backend_name, generator_type) tuple
        """
        registry = ProviderRegistry.get_instance()
        generator_type = None

        if tool_id and ':' in str(tool_id):
            result = registry.get_tool(str(tool_id))
            if not result:
                raise ValueError(f"Tool not found: {tool_id}")
            provider, tool_descriptor = result
            generator_type = tool_descriptor.metadata.get('generator_type', 'unknown')

            if not backend_name:
                provider_id = provider.provider_id
                if provider_id.startswith("builtin:"):
                    backend_name = provider_id.split(":", 1)[1]
                else:
                    backend_name = provider_id
        else:
            if not backend_name:
                backend_name = generator_name
            if not backend_name:
                raise ValueError("No backend_name or tool_id provided")

            provider_id = f"builtin:{backend_name.lower()}"
            provider = registry._providers.get(provider_id)
            if not provider:
                raise ValueError(f"Backend not found: {backend_name}")
            if hasattr(provider, '_config'):
                generator_type = getattr(provider._config, 'type', 'unknown')
            else:
                generator_type = 'unknown'

        return backend_name, generator_type

    async def commit_submission(
        self, session: AsyncSession, profile_id: str, job: GenerationJob, prompts: ExecutionPrompts | None,
    ) -> None:
        """Publish execution inputs before a polling worker can see a new or retried job."""
        if not prompts:
            await session.commit()
            return
        await session.flush()
        key = (profile_id, job.id, job.created_at)
        self._prompts[key] = prompts
        try:
            await session.commit()
        except BaseException:
            self._prompts.pop(key, None)
            raise

    async def _create_job(
        self,
        generator_name: str,
        model_name: str,
        folder_path: str,
        parameters: Dict[str, Any],
        auto_delete_duration: Optional[str],
        generator_instance_id: Optional[str],
        backend_name: Optional[str],
        task_type: str,
        tool_id: Optional[str],
        preset_id: Optional[int],
        project_id: Optional[int] = None,
        batch_id: Optional[str] = None,
        batch_total: Optional[int] = None,
        batch_output_title: Optional[str] = None,
        batch_input_set_ids: Optional[List[int]] = None,
        output_disposition: str = 'asset',
        output_context_kind: Optional[str] = None,
        output_context_id: Optional[str] = None,
        consume_pending_request: bool = True,
        client_ref: Optional[str] = None,
        failed_error: Optional[str] = None,
    ) -> int:
        """Shared implementation for creating and submitting a generation job.

        Handles tool resolution, folder validation, DB commit, pending counter
        management, and WebSocket broadcast for both single and batch jobs.
        With ``failed_error`` the job is made already failed with that error (a
        batch child whose prompt failed): never run, and announced as a failed job.

        Returns:
            Job ID
        """
        if not generator_instance_id:
            generator_instance_id = "legacy-generate-tab"

        try:
            backend_name, generator_type = self._resolve_backend_info(tool_id, backend_name, generator_name)
            profile_id = get_current_profile()

            # Output placement is server-owned. ``folder_path`` remains in the
            # request/job schema only for compatibility with older clients.
            staging_dir = app_dirs.get_managed_staging_dir(profile_id, "generated")
            staging_dir.mkdir(parents=True, exist_ok=True)
            folder_path = str(staging_dir)

            # Store batch metadata in the flat params for use during completion (first job only)
            parameters = dict(parameters)
            if batch_id and batch_total is not None:
                parameters["_batch_pending_settlement"] = True
                if batch_output_title:
                    parameters["_batch_output_title"] = batch_output_title
                if batch_input_set_ids:
                    parameters["_batch_input_set_ids"] = batch_input_set_ids

            # Run correlation: one ephemeral runId per user-initiated pipeline.
            # Chain-step jobs arrive with the base job's _run_id already set.
            from pipeline_telemetry import new_run_id
            parameters.setdefault("_run_id", new_run_id())

            # One-shot flow-as-tool: tag this generation so the worker keeps its media
            # out of the library (ephemeral; hard-deleted when the run ends). The
            # contextvar is set by run_flow_once and inherited by the tool evaluator.
            from flow_runtime.ephemeral import current_ephemeral_run_id
            _eph_run = current_ephemeral_run_id()
            if _eph_run is not None:
                parameters["_ephemeral_run_id"] = _eph_run
                output_disposition = 'ephemeral'
                output_context_kind = None
                output_context_id = None

            from result_disposition_service import validate_output_disposition
            validate_output_disposition(
                output_disposition, output_context_kind, output_context_id
            )

            log.info(f"Creating job: backend_name={backend_name}, tool_id={tool_id}" +
                     (f", batch_id={batch_id}" if batch_id else ""))
            tool = ProviderRegistry.get_instance().get_tool(tool_id) if tool_id else None
            schema = tool[1].parameter_schema if tool else None
            parameters, prompts = ExecutionPrompts.prepare(rules_for(profile_id), parameters, schema)
            if prompts and failed_error is not None:
                failed_error = prompts.rules.error(failed_error)
                if parameters.get("_requires_prompt"):
                    parameters = {k: parameters[k] for k in BATCH_KEYS if k in parameters}
                    parameters["_scrubbed"] = True
                prompts = None

            created_at = datetime.utcnow()
            job = GenerationJob(
                status='queued' if failed_error is None else 'failed',
                error=failed_error,
                completed_at=None if failed_error is None else created_at,
                task_type=task_type,
                generator_type=generator_type,
                generator_name=generator_name,
                backend_name=backend_name,
                generator_instance_id=generator_instance_id,
                model_name=model_name,
                parameters=json.dumps(parameters),
                folder_path=folder_path,
                created_at=created_at,
                auto_delete_duration=auto_delete_duration,
                tool_id=tool_id,
                preset_id=preset_id,
                project_id=project_id,
                batch_id=batch_id,
                batch_total=batch_total,
                output_disposition=output_disposition,
                output_context_kind=output_context_kind,
                output_context_id=output_context_id,
            )

            async with self._get_db(profile_id).async_session_maker() as session:
                # Queue submission is the authoritative first-use boundary. Both
                # the REST Tool View and agent/internal callers come through here.
                input_media_ids = generation_input_media_ids(parameters, schema=schema)
                if input_media_ids and failed_error is None:
                    await clear_auto_delete_for_media(
                        session, input_media_ids, self._websocket_manager
                    )
                session.add(job)
                if input_media_ids:
                    from agent_media_retention import retain_job_inputs
                    await session.flush()
                    await retain_job_inputs(session, job.id, generation_input_media_ids(
                        parameters, schema=schema, include_inspiration=False))
                # A chat runtime's generation: its intent is claimed and linked in
                # this same commit, or (after a Stop) the job is never created.
                from agent_runtime.intents import admit_job
                await admit_job(session, parameters, job)
                await self.commit_submission(session, profile_id, job, prompts)
                await session.refresh(job)
                job_id = job.id

            if failed_error is not None:
                # Announced as any job that fails is, so its tile shows the reason.
                if self._websocket_manager:
                    failed_data = {
                        'job': await self.get_job(job_id, profile_id=profile_id),
                        'generator_instance_id': generator_instance_id,
                    }
                    if batch_id:
                        failed_data['batch_id'] = batch_id
                    if client_ref:
                        failed_data['client_ref'] = client_ref
                    await self._websocket_manager.broadcast('generation_job_failed', failed_data)
                return job_id

            # Wake workers immediately
            self._job_submitted_event.set()

            # Broadcast job queued event
            if self._websocket_manager:
                broadcast_data = {
                    'job': job.to_dict(),
                    'generator_instance_id': generator_instance_id,
                }
                if batch_id:
                    broadcast_data['batch_id'] = batch_id
                if client_ref:
                    broadcast_data['client_ref'] = client_ref
                await self._websocket_manager.broadcast('generation_job_queued', broadcast_data)

            # Track tool usage telemetry (toolRef/toolSource/modelFamily via the
            # classification helpers — raw tool ids / model strings never egress)
            from telemetry import get_telemetry_client
            from pipeline_telemetry import tool_job_props
            tool_used_props = tool_job_props(job)
            # Add controlnet preprocessor info if present
            input_preprocessors = parameters.get("_input_preprocessors", [])
            if input_preprocessors:
                # Use first preprocessor name (primary controlnet)
                tool_used_props["controlnet"] = input_preprocessors[0]
            get_telemetry_client().track("tool_used", tool_used_props, category="generation")

            return job_id
        finally:
            # Consume a forever-mode reservation only when the caller says this
            # submit was triggered by a reserved work request. Manual submits
            # and local follow-up submits can happen while pending reservations
            # exist for the same client; they must not steal those slots.
            if consume_pending_request and backend_name and generator_instance_id:
                # Consume this client's own oldest reservation on this backend.
                if self._release_oldest_owned_reservation(generator_instance_id, backend_name):
                    log.debug(f"Forever mode: job submitted by {generator_instance_id} for {backend_name}")

    async def submit_job(
        self,
        generator_name: str,
        model_name: str,
        folder_path: str,
        parameters: Dict[str, Any],
        auto_delete_duration: Optional[str] = None,
        generator_instance_id: Optional[str] = None,
        backend_name: Optional[str] = None,
        task_type: str = "text-to-image",
        tool_id: Optional[str] = None,
        preset_id: Optional[int] = None,
        project_id: Optional[int] = None,
        output_disposition: str = 'asset',
        output_context_kind: Optional[str] = None,
        output_context_id: Optional[str] = None,
        consume_pending_request: bool = True,
        client_ref: Optional[str] = None,
    ) -> int:
        """Submit a new generation job to the queue.

        ``parameters`` is a single flat dict holding everything (prompt,
        input_images, mask, seed, steps, cfg, loras, ...).

        Returns:
            Job ID
        """
        return await self._create_job(
            generator_name=generator_name, model_name=model_name,
            folder_path=folder_path, parameters=parameters,
            auto_delete_duration=auto_delete_duration,
            generator_instance_id=generator_instance_id,
            backend_name=backend_name, task_type=task_type,
            tool_id=tool_id, preset_id=preset_id,
            project_id=project_id,
            output_disposition=output_disposition,
            output_context_kind=output_context_kind,
            output_context_id=output_context_id,
            consume_pending_request=consume_pending_request,
            client_ref=client_ref,
        )

    async def submit_batch_job(
        self,
        generator_name: str,
        model_name: str,
        folder_path: str,
        parameters: Dict[str, Any],
        batch_id: str,
        batch_total: Optional[int] = None,
        batch_output_title: Optional[str] = None,
        batch_input_set_ids: Optional[List[int]] = None,
        auto_delete_duration: Optional[str] = None,
        generator_instance_id: Optional[str] = None,
        backend_name: Optional[str] = None,
        task_type: str = "text-to-image",
        tool_id: Optional[str] = None,
        preset_id: Optional[int] = None,
        project_id: Optional[int] = None,
        output_disposition: str = 'asset',
        output_context_kind: Optional[str] = None,
        output_context_id: Optional[str] = None,
        consume_pending_request: bool = True,
        client_ref: Optional[str] = None,
    ) -> int:
        """Submit a generation job that is part of a batch.

        Returns:
            Job ID
        """
        return await self._create_job(
            generator_name=generator_name, model_name=model_name,
            folder_path=folder_path, parameters=parameters,
            auto_delete_duration=auto_delete_duration,
            generator_instance_id=generator_instance_id,
            backend_name=backend_name, task_type=task_type,
            tool_id=tool_id, preset_id=preset_id,
            project_id=project_id,
            batch_id=batch_id, batch_total=batch_total,
            batch_output_title=batch_output_title,
            batch_input_set_ids=batch_input_set_ids,
            output_disposition=output_disposition,
            output_context_kind=output_context_kind,
            output_context_id=output_context_id,
            consume_pending_request=consume_pending_request,
            client_ref=client_ref,
        )

    async def submit_failed_batch_job(self, *, error: str, **fields: Any) -> int:
        """A batch child whose prompt failed before it could be queued, as a job of the
        batch that has failed with `error` (same fields as submit_batch_job). The batch's
        count closes over it when settle_batch runs."""
        fields.setdefault("auto_delete_duration", None)
        fields.setdefault("preset_id", None)
        # Register before the failed slot becomes visible to sibling workers.
        # The response callback closes the batch once the client has its ID.
        key = (get_current_profile(), fields["batch_id"])
        if key not in self._pending_batch_responses:
            self._pending_batch_responses.add(key)
            # An aborted request may never run its response callback.
            asyncio.current_task().add_done_callback(lambda _: self._pending_batch_responses.discard(key))
        return await self._create_job(**fields, failed_error=error)

    async def settle_batch(self, batch_id: str, profile_id: Optional[str] = None) -> None:
        """Count a batch's progress again, closing it if every job has finished: for
        jobs made already failed (submit_failed_batch_job), which no worker settles."""
        profile_id = profile_id or get_current_profile()
        self._pending_batch_responses.discard((profile_id, batch_id))
        async with self._get_db(profile_id).async_session_maker() as session:
            job = (await session.execute(
                select(GenerationJob)
                .where(GenerationJob.batch_id == batch_id, GenerationJob.status == 'failed')
                .order_by(GenerationJob.id.desc())
                .limit(1)
            )).scalar_one_or_none()
        if job is not None:
            await self._handle_batch_job_completion(job, None, profile_id)

    def wake_workers(self) -> None:
        """Wake idle workers to scan for runnable jobs now (new work or capacity)."""
        self._job_submitted_event.set()

    async def get_job(self, job_id: int, profile_id: str = None) -> Optional[Dict[str, Any]]:
        """Get job details by ID.

        Args:
            job_id: The job ID to look up
            profile_id: Optional profile to search in. If not provided, searches all profiles.
        """
        if profile_id:
            # Fast path: known profile
            async with self._get_db(profile_id).async_session_maker() as session:
                result = await session.execute(
                    select(GenerationJob, Asset)
                    .outerjoin(Asset, GenerationJob.result_asset_id == Asset.id)
                    .where(GenerationJob.id == job_id)
                )
                row = result.one_or_none()
                return await generation_job_detail(session, *row) if row else None
        else:
            # Search all profile databases
            for pid, db in self._get_all_jobs_dbs():
                async with db.async_session_maker() as session:
                    result = await session.execute(
                        select(GenerationJob, Asset)
                        .outerjoin(Asset, GenerationJob.result_asset_id == Asset.id)
                        .where(GenerationJob.id == job_id)
                    )
                    row = result.one_or_none()
                    if row:
                        return await generation_job_detail(session, *row)
            return None

    async def list_jobs(
        self,
        status: Optional[str] = None,
        generator_instance_id: Optional[str] = None,
        feed_scope: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "created_at",
        completed_before: Optional[datetime] = None,
        completed_before_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """List generation jobs whose canonical result Asset is still active.

        Returns job dicts with inline media data (file_hash, markers, generation_time) to avoid N+1 queries.

        order="completed_at" sorts by (completed_at DESC, id DESC) — the
        slideshow's canonical completed-history order. completed_before /
        completed_before_id apply a keyset cursor in that same order, letting
        clients page history strictly older than an anchor job.
        """
        # Filter by current profile and use that profile's database
        profile_id = get_current_profile()

        async with self._get_db(profile_id).async_session_maker() as session:
            # Select both job and media to include media data in response;
            # visible_job_conditions() relies on these outerjoins.
            query = (
                select(GenerationJob, MediaItem, Asset)
                .outerjoin(MediaItem, GenerationJob.result_media_id == MediaItem.id)
                .outerjoin(Asset, GenerationJob.result_asset_id == Asset.id)
                .where(*visible_job_conditions())
            )

            if status:
                query = query.where(GenerationJob.status == status)

            if generator_instance_id:
                query = query.where(GenerationJob.generator_instance_id == generator_instance_id)

            if feed_scope:
                query = query.where(feed_scope_condition(feed_scope))

            if completed_before is not None:
                query = query.where(
                    completed_before_condition(completed_before, completed_before_id)
                )

            if order == "completed_at":
                query = query.order_by(
                    GenerationJob.completed_at.desc(), GenerationJob.id.desc()
                )
            else:
                query = query.order_by(GenerationJob.created_at.desc())
            query = query.limit(limit).offset(offset)

            result = await session.execute(query)
            rows = result.all()

            # Collect media IDs that need marker loading
            media_ids = [media.id for job, media, asset in rows if media is not None]

            asset_ids = [asset.id for job, media, asset in rows if asset is not None]

            # Batch load canonical Asset markers, with Media markers retained
            # only for provisional non-Asset results.
            markers_by_media = {}
            if media_ids:
                from database import MediaMarker, Marker
                marker_query = (
                    select(MediaMarker, Marker)
                    .join(Marker, MediaMarker.marker_id == Marker.id)
                    .where(MediaMarker.media_id.in_(media_ids))
                    .where(MediaMarker.source != 'suppressed')
                )
                marker_result = await session.execute(marker_query)
                for media_marker, marker in marker_result.all():
                    if media_marker.media_id not in markers_by_media:
                        markers_by_media[media_marker.media_id] = []
                    markers_by_media[media_marker.media_id].append(marker.to_dict())

            markers_by_asset = {}
            if asset_ids:
                from database import AssetMarker, Marker
                marker_result = await session.execute(
                    select(AssetMarker, Marker)
                    .join(Marker, AssetMarker.marker_id == Marker.id)
                    .where(
                        AssetMarker.asset_id.in_(asset_ids),
                        AssetMarker.deleted_at.is_(None),
                        AssetMarker.source != 'suppressed',
                    )
                )
                for asset_marker, marker in marker_result.all():
                    markers_by_asset.setdefault(asset_marker.asset_id, []).append(
                        marker.to_dict()
                    )

            # Build response with inline media data
            jobs_list = []
            parameters = await projected_job_parameters(session, (j for j, _, _ in rows), (m for _, m, _ in rows))
            for job, media, asset in rows:
                job_dict = generation_job_payload(job, asset)
                job_dict["parameters"] = parameters[job.id]

                # Add inline media data if media exists
                if media:
                    job_dict['result_file_hash'] = media.file_hash
                    if media.duration:
                        job_dict['result_duration'] = media.duration

                    # Extract generation_time from generation_metadata
                    if media.generation_metadata:
                        try:
                            gen_meta = json.loads(media.generation_metadata) if isinstance(media.generation_metadata, str) else media.generation_metadata
                            gen_time = gen_meta.get('generation_time') or (gen_meta.get('parameters') or {}).get('generation_time')
                            if gen_time:
                                job_dict['result_generation_time'] = gen_time
                        except (json.JSONDecodeError, TypeError):
                            pass

                    # Add markers
                    job_dict['result_markers'] = (
                        markers_by_asset.get(asset.id, [])
                        if asset is not None
                        else markers_by_media.get(media.id, [])
                    )

                jobs_list.append(job_dict)

            return jobs_list

    async def count_completed_jobs(
        self,
        generator_instance_id: Optional[str] = None,
        feed_scope: Optional[str] = None,
        completed_before: Optional[datetime] = None,
        completed_before_id: Optional[int] = None,
    ) -> int:
        """Count user-visible completed jobs, optionally strictly older than a
        (completed_at, id) anchor. Same visibility rules as list_jobs."""
        profile_id = get_current_profile()

        async with self._get_db(profile_id).async_session_maker() as session:
            query = (
                select(func.count())
                .select_from(GenerationJob)
                .outerjoin(MediaItem, GenerationJob.result_media_id == MediaItem.id)
                .outerjoin(Asset, GenerationJob.result_asset_id == Asset.id)
                .where(*visible_job_conditions())
                .where(GenerationJob.status == 'completed')
                .where(GenerationJob.result_media_id.is_not(None))
            )

            if generator_instance_id:
                query = query.where(GenerationJob.generator_instance_id == generator_instance_id)

            if feed_scope:
                query = query.where(feed_scope_condition(feed_scope))

            if completed_before is not None:
                query = query.where(
                    completed_before_condition(completed_before, completed_before_id)
                )

            result = await session.execute(query)
            return int(result.scalar() or 0)

    async def cancel_job(self, job_id: int, profile_id: Optional[str] = None, error: str = 'Cancelled by user') -> bool:
        """
        Cancel a job if it's still queued, assigned, or processing.

        If the job is currently processing, this will send an interrupt
        signal to the provider to stop the generation. ``profile_id`` limits
        the search to one profile (job ids are profile-local).

        Returns:
            True if cancelled, False if job not found or already completed
        """
        from providers import ProviderRegistry

        only_profile = profile_id
        # Search all profile databases to find the job
        for profile_id, db in self._get_all_jobs_dbs():
            if only_profile is not None and profile_id != only_profile:
                continue
            async with db.async_session_maker() as session:
                result = await session.execute(
                    select(GenerationJob).where(GenerationJob.id == job_id)
                )
                job = result.scalar_one_or_none()

                if not job:
                    continue  # Try next profile

                if job.status not in ['queued', 'assigned', 'processing']:
                    return False

                # Store info before updating job status
                backend_name = job.backend_name
                tool_id = job.tool_id
                was_processing = job.status == 'processing'

                # Mark as cancelled and immediately scrub prompt/input parameters,
                # only if it is still active (a finalizer may have completed it since the read).
                cancelled_at = datetime.utcnow()
                scrubbed_params = _scrub_cancelled_job_parameters(job)
                changed = await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job_id,
                           GenerationJob.status.in_(['queued', 'assigned', 'processing']))
                    .values(
                        status='cancelled',
                        error=error,
                        completed_at=cancelled_at,
                        parameters=scrubbed_params,
                    )
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
                if not changed.rowcount:
                    return False
                self._prompts.pop((profile_id, job_id, job.created_at), None)
                job.status = 'cancelled'
                job.error = error
                job.completed_at = cancelled_at

                # Track cancellation telemetry (durationMs = elapsed-at-cancel) before
                # overwriting in-memory parameters so run_id_for_job can still inspect it.
                try:
                    from telemetry import get_telemetry_client
                    from pipeline_telemetry import tool_job_props, emit_pipeline_settled
                    elapsed_ms = (
                        int((job.completed_at - job.created_at).total_seconds() * 1000)
                        if job.created_at else 0
                    )
                    get_telemetry_client().track("tool_cancelled", {
                        **tool_job_props(job),
                        "durationMs": max(0, elapsed_ms),
                    }, category="generation")
                    emit_pipeline_settled(job, "cancelled", completed_at=job.completed_at)
                except Exception:
                    log.debug("cancel telemetry failed", exc_info=True)
                job.parameters = scrubbed_params

                guard = self._dispatch_guards.get((profile_id, job_id))
                if guard is not None:
                    guard.set()

                # If job was processing, send cancel signal to the provider
                if was_processing and tool_id:
                    try:
                        # Extract provider_id from full tool_id (format: "provider_id:tool_slug")
                        provider_id = tool_id.split(':')[0] if ':' in tool_id else tool_id
                        registry = ProviderRegistry.get_instance()
                        provider = registry.get_provider(provider_id)
                        if provider and hasattr(provider, 'cancel_execution'):
                            request_id = f"job-{db.db_guid}-{job_id}"
                            log.info("sending cancel to provider", provider_id=provider_id, request_id=request_id)
                            await provider.cancel_execution(request_id)
                    except Exception as e:
                        log.warning("failed to send cancel to provider", error=str(e))

                # Release backend capacity if job was assigned/processing
                if backend_name:
                    from backend_registry import get_backend_registry
                    backend_registry = get_backend_registry()
                    await backend_registry.release_job(backend_name, job_id, profile_id)

                # Broadcast job cancelled event
                if self._websocket_manager:
                    with ProfileScope(profile_id):
                        await self._websocket_manager.broadcast('generation_job_cancelled', {
                            'job': job.to_dict(),
                            'generator_instance_id': job.generator_instance_id,
        
                        })

                if job.batch_id:
                    await self._handle_batch_job_completion(job, None, profile_id)

                # Refill forever-mode slots now that capacity was freed
                if backend_name:
                    await self._fill_available_slots(backend_name)

                return True

        return False  # Job not found in any profile

    async def delete_job(self, job_id: int, profile_id: str) -> bool:
        """
        Hard delete a job from ``profile_id``'s database (job ids are profile-local).
        Only allows deleting failed or cancelled jobs.

        Returns:
            True if deleted, False if job not found or not in deletable state
        """
        for pid, db in self._get_all_jobs_dbs():
            if pid != profile_id:
                continue
            async with db.async_session_maker() as session:
                result = await session.execute(
                    select(GenerationJob).where(GenerationJob.id == job_id)
                )
                job = result.scalar_one_or_none()

                if not job:
                    continue  # Try next profile

                # Only allow deleting failed or cancelled jobs. Batch rows stay:
                # they hold the batch's total and count toward its settlement.
                if job.status not in ['failed', 'cancelled'] or job.batch_id:
                    return False

                generator_instance_id = job.generator_instance_id
                await session.delete(job)
                await session.commit()

                # Broadcast job deleted event
                if self._websocket_manager:
                    with ProfileScope(profile_id):
                        await self._websocket_manager.broadcast('generation_job_deleted', {
                            'job_id': job_id,
                            'generator_instance_id': generator_instance_id,
        
                        })

                return True

        return False  # Job not found in any profile

    async def cleanup_stale_jobs(self):
        """Interrupt all unfinished work before workers start. The startup purge
        removes standalone failures. Batch slots must count toward settlement."""
        self._prompts.clear()
        self._pending_batch_responses.clear()
        terminal_statuses = {'completed', 'failed', 'cancelled'}
        for profile_id, db in self._get_all_jobs_dbs():
            try:
                affected_batches = {}
                async with db.async_session_maker() as session:
                    result = await session.execute(
                        select(GenerationJob).where(
                            GenerationJob.status.notin_(terminal_statuses)
                        )
                    )
                    for job in result.scalars().all():
                        job.parameters = _scrub_cancelled_job_parameters(job)
                        job.status = 'failed'
                        job.error = 'Interrupted by server restart'
                        job.completed_at = datetime.utcnow()
                        if job.batch_id:
                            affected_batches[job.batch_id] = job

                    # Close interrupted batch submissions: no HTTP handler from a
                    # previous process can create missing children after restart, so
                    # clamp batch_total to the persisted child count.
                    batch_rows = list(
                        await session.scalars(
                            select(GenerationJob).where(
                                GenerationJob.batch_id.is_not(None)
                            )
                        )
                    )
                    by_batch: dict[str, list[GenerationJob]] = {}
                    for row in batch_rows:
                        if row.batch_id:
                            by_batch.setdefault(row.batch_id, []).append(row)
                    for batch_id, rows in by_batch.items():
                        anchors = [r for r in rows if r.batch_total is not None]
                        if not anchors:
                            continue
                        pending = batch_pending_settlement(anchors[0])
                        if pending is False:
                            # Settled batches can have fewer rows after permanent deletion.
                            continue
                        if pending is None and batch_id in affected_batches:
                            # Preserve the settlement guard on interrupted legacy batches.
                            anchor = anchors[0]
                            params = decode_metadata(anchor.parameters)
                            params["_batch_pending_settlement"] = True
                            anchor.parameters = json.dumps(params)
                        if pending:
                            affected_batches.setdefault(batch_id, rows[0])
                        if len(rows) < max(r.batch_total for r in anchors):
                            actual_total = len(rows)
                            for r in rows:
                                if r.batch_total is not None:
                                    r.batch_total = actual_total
                            affected_batches.setdefault(batch_id, rows[0])

                    # No worker may pick up a previous process's queue if later
                    # retention or batch settlement work fails.
                    await session.commit()
            except Exception:
                log.exception(f"Failed to interrupt stale jobs for profile {profile_id}")
                raise

            try:
                from agent_media_retention import collect_settled_inputs
                async with db.async_session_maker() as session:
                    with ProfileScope(profile_id):
                        await collect_settled_inputs(session, startup=True)
                    await session.commit()
            except Exception:
                log.exception(f"Failed to collect settled inputs for profile {profile_id}")

            for batch_id, job in affected_batches.items():
                try:
                    # The worker may have committed its result without creating
                    # the output set. Seed it before finalizing persisted members.
                    rows = by_batch[batch_id]
                    media = None
                    if not any(r.batch_output_set_id for r in rows):
                        async with db.async_session_maker() as session:
                            for child in rows:
                                if child.status == "completed" and child.result_media_id:
                                    media = await session.get(MediaItem, child.result_media_id)
                                    if media and media.deleted_at is None:
                                        job = child
                                        break
                                    media = None
                    await self._handle_batch_job_completion(job, media, profile_id)
                except Exception:
                    log.exception(f"Failed to settle interrupted batch {batch_id} for profile {profile_id}")

    async def purge_failed_and_cancelled_jobs(
        self,
        *,
        failed_ttl: timedelta = FAILED_JOB_RETENTION,
        cancelled_ttl: timedelta = CANCELLED_JOB_RETENTION,
        legacy_batch_ttl: timedelta = FAILED_JOB_RETENTION,
        now: Optional[datetime] = None,
    ) -> Dict[str, int]:
        """Hard-delete expired standalone failed/cancelled jobs and scrub parameters on
        settled batch failed/cancelled rows so failed/cancelled prompts aren't retained."""
        current = now or datetime.utcnow()
        failed_cutoff = current - failed_ttl
        cancelled_cutoff = current - cancelled_ttl
        legacy_batch_cutoff = current - legacy_batch_ttl
        deleted_failed = 0
        deleted_cancelled = 0
        scrubbed_batch = 0

        for profile_id, db in self._get_all_jobs_dbs():
            try:
                async with db.async_session_maker() as session:
                    job_ts = func.coalesce(GenerationJob.completed_at, GenerationJob.created_at)

                    res_failed = await session.execute(
                        delete(GenerationJob).where(
                            GenerationJob.batch_id.is_(None),
                            GenerationJob.status == 'failed',
                            job_ts <= failed_cutoff,
                        )
                    )
                    deleted_failed += res_failed.rowcount or 0

                    res_cancelled = await session.execute(
                        delete(GenerationJob).where(
                            GenerationJob.batch_id.is_(None),
                            GenerationJob.status == 'cancelled',
                            job_ts <= cancelled_cutoff,
                        )
                    )
                    deleted_cancelled += res_cancelled.rowcount or 0

                    # Scrub parameters on failed/cancelled rows belonging to settled batches:
                    # zero active jobs AND all expected batch_total children have been created
                    # and reached a terminal state. Preserve internal settlement bookkeeping
                    # keys so queued completion handlers still see batch flags.
                    # Only materialize siblings of failures still needing a scrub,
                    # not the entire completed history on every timer tick.
                    params = GenerationJob.parameters
                    candidates = select(GenerationJob.batch_id).where(
                        GenerationJob.status.in_(("failed", "cancelled")),
                        GenerationJob.batch_id.is_not(None),
                        func.json_type(func.iif(func.json_valid(params), params, "{}"), "$._scrubbed")
                        .is_distinct_from("true"),
                    )
                    batch_rows = await session.scalars(
                        select(GenerationJob).where(GenerationJob.batch_id.in_(candidates))
                    )
                    by_batch: dict[str, list[GenerationJob]] = {}
                    for row in batch_rows:
                        if row.batch_id:
                            by_batch.setdefault(row.batch_id, []).append(row)

                    profile_scrubbed_ids: list[int] = []
                    for rows in by_batch.values():
                        if any(r.status in ('queued', 'assigned', 'processing') for r in rows):
                            continue
                        totals = [r.batch_total for r in rows if r.batch_total is not None]
                        if totals:
                            expected_total = max(totals)
                            terminal_count = sum(
                                1 for r in rows if r.status in ('completed', 'failed', 'cancelled')
                            )
                            if terminal_count < expected_total:
                                continue
                        else:
                            # Legacy rows without batch_total: wait until the newest row in
                            # the batch is past legacy_batch_ttl (FAILED_JOB_RETENTION by
                            # default, even during startup where standalone failed_ttl=0) so
                            # recent legacy failed siblings stay retryable and their inputs
                            # survive the startup privacy sweep.
                            timestamps = [
                                (r.completed_at or r.created_at)
                                for r in rows
                                if (r.completed_at or r.created_at) is not None
                            ]
                            if not timestamps or max(timestamps) > legacy_batch_cutoff:
                                continue
                        for r in rows:
                            if r.status not in ('failed', 'cancelled'):
                                continue
                            scrubbed = _scrubbed_batch_parameters(r.parameters)
                            if await _conditional_scrub_job_parameters(session, r, scrubbed):
                                scrubbed_batch += 1
                                profile_scrubbed_ids.append(r.id)

                    from agent_media_retention import collect_settled_inputs
                    with ProfileScope(profile_id):
                        await collect_settled_inputs(session)
                    await session.commit()
                if profile_scrubbed_ids and self._websocket_manager:
                    await self._websocket_manager.broadcast(
                        "generation_jobs_scrubbed",
                        {
                            "profile_id": profile_id,
                            "job_ids": profile_scrubbed_ids,
                        },
                    )
            except Exception:
                log.exception(f"Failed to purge failed/cancelled jobs for profile {profile_id}")

        if deleted_failed or deleted_cancelled or scrubbed_batch:
            log.info(
                "purged failed/cancelled generation jobs",
                deleted_failed=deleted_failed,
                deleted_cancelled=deleted_cancelled,
                scrubbed_batch=scrubbed_batch,
            )
        return {
            "deleted_failed": deleted_failed,
            "deleted_cancelled": deleted_cancelled,
            "scrubbed_batch": scrubbed_batch,
        }

    async def cleanup_terminal_jobs_loop(
        self,
        interval_seconds: float = TERMINAL_JOB_CLEANUP_INTERVAL_SECONDS,
    ) -> None:
        """Periodically hard-delete expired failed/cancelled jobs and scrub settled batch failures."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.purge_failed_and_cancelled_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("periodic failed/cancelled job cleanup failed")

    async def cleanup_disconnected_backend(self, backend_name: str) -> int:
        """Clean up all queue state when a backend disconnects.

        Resets pending work request counters and requeues active jobs.
        """
        # Clear global pending work requests for this backend
        old_pending = self._pending_work_requests.pop(backend_name, 0)
        if old_pending > 0:
            log.info(f"Cleared {old_pending} pending work requests for disconnected backend {backend_name}")

        # Clear per-client pending counts for clients on this backend
        if backend_name in self._forever_mode_clients:
            for client_id in self._forever_mode_clients[backend_name]:
                self._pending_work_requests_per_client.pop(client_id, None)

        # Requeue any active jobs
        return await self.requeue_jobs_for_backend(backend_name)

    async def _settle_disconnected_job(self, job_id: int, profile_id: str, error: str) -> str | None:
        """Persist a bounded retry in job metadata, shared by both disconnect paths."""
        async with self._disconnect_retry_lock:
            async with self._get_db(profile_id).async_session_maker() as session:
                job = await session.get(GenerationJob, job_id)
                if job is None or job.status not in ('assigned', 'processing'):
                    return None  # Never resurrect cancellation or count a disconnect twice.
                params = json.loads(job.parameters)
                retries = params.get('_disconnect_retries', 0)
                if retries < MAX_DISCONNECT_RETRIES:
                    params['_disconnect_retries'] = retries + 1
                    values = dict(parameters=json.dumps(params), status='queued',
                                  assigned_at=None, started_at=None, worker_id=None)
                else:
                    prompts = self._prompts.get((profile_id, job.id, job.created_at))
                    if prompts:
                        error = prompts.rules.error(error)
                    values = dict(
                        status='failed', completed_at=datetime.utcnow(),
                        error=f'Generation failed after {retries + 1} attempts because the provider kept disconnecting: {error}',
                    )
                    if params.get("_requires_prompt"):
                        values["parameters"] = _scrub_cancelled_job_parameters(job)
                changed = await session.execute(
                    update(GenerationJob).where(
                        GenerationJob.id == job_id,
                        GenerationJob.status == job.status,
                        GenerationJob.parameters == job.parameters,
                    ).values(**values)
                )
                if not changed.rowcount:
                    return None  # Cancellation or another settlement won the race.
                await session.commit()
                if job.status == "failed":
                    self._prompts.pop((profile_id, job.id, job.created_at), None)
        if self._websocket_manager:
            with ProfileScope(profile_id):
                await self._websocket_manager.broadcast(f'generation_job_{job.status}', {
                    'job': job.to_dict(),
                    'generator_instance_id': job.generator_instance_id,
                })
        if job.status == 'failed' and job.batch_id:
            await self._handle_batch_job_completion(job, None, profile_id)
        if job.backend_name:
            await self.scheduler.on_job_completed(job.id, job.backend_name, profile_id)
            if job.status == 'failed':
                await self._fill_available_slots(job.backend_name)
        self._job_submitted_event.set()
        return job.status

    async def requeue_jobs_for_backend(self, backend_name: str) -> int:
        """Recover orphan assignments; live workers settle their own disconnect."""
        requeued_count = 0
        for profile_id, db in self._get_all_jobs_dbs():
            async with db.async_session_maker() as session:
                ids = list(await session.scalars(
                    select(GenerationJob.id).where(
                        GenerationJob.backend_name == backend_name,
                        GenerationJob.status.in_(['assigned', 'processing']),
                    )
                ))
            for job_id in ids:
                # The provider wakes the execution waiter on disconnect. Let
                # that worker release its slot before another attempt starts.
                if (profile_id, job_id) in self._executing_jobs:
                    continue
                status = await self._settle_disconnected_job(
                    job_id, profile_id, 'Provider connection lost',
                )
                requeued_count += status == 'queued'
        return requeued_count

    async def start_workers(self, num_workers: int = 2):
        """Start worker tasks to process the queue."""
        if self._workers_running:
            return

        self._workers_running = True
        self._refills_closed = False
        # Pick up submissions made in this process before workers started.
        self._job_submitted_event.set()

        for i in range(num_workers):
            task = asyncio.create_task(self._worker_loop(i))
            self._worker_tasks.append(task)

    async def stop_workers(self):
        """Stop all worker tasks."""
        self._workers_running = False

        # No new refills once shutdown begins; cancel the scheduled ones before
        # the resources they use (sockets, databases) go away.
        self._refills_closed = True
        refills = list(self._refill_tasks)
        for task in refills:
            task.cancel()
        if refills:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*refills, return_exceptions=True), timeout=2.0
                )
            except asyncio.TimeoutError:
                log.warning("forever-mode refills did not stop in time during shutdown")

        for task in self._worker_tasks:
            task.cancel()

        # Wait for tasks with internal timeout to avoid blocking shutdown
        if self._worker_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._worker_tasks, return_exceptions=True),
                    timeout=2.0
                )
            except asyncio.TimeoutError:
                log.warning("worker tasks did not finish in time during shutdown")
        self._worker_tasks = []

        # Let in-flight post-processing tails finish so we don't drop the DB
        # record / metadata for a generation that already completed on the GPU.
        if self._finalize_tasks:
            try:
                await asyncio.wait_for(self._await_finalizers(), timeout=10.0)
            except asyncio.TimeoutError:
                log.warning("post-processing tails did not finish in time during shutdown")

    async def _worker_loop(self, worker_id: int):
        """Worker loop that requests jobs from scheduler and processes them.

        Polls all profile databases for jobs to ensure complete profile isolation.
        Uses round-robin across profiles for fairness.
        """
        worker_id_str = f"worker-{worker_id}"
        log.info(f"Generation worker {worker_id} started")

        # Get all available backends to round-robin across them
        from backend_registry import get_backend_registry
        backend_registry = get_backend_registry()

        # Track last profile index for round-robin fairness across profiles
        last_profile_idx = 0

        while self._workers_running:
            try:
                try:
                    await asyncio.wait_for(
                        self._job_submitted_event.wait(), timeout=300.0
                    )
                except asyncio.TimeoutError:
                    # Check for submissions whose in-process notification was missed.
                    pass
                self._job_submitted_event.clear()

                # Get list of all backends
                backends = await backend_registry.list_backends()
                backend_names = list(backends.keys())

                if not backend_names:
                    log.warning(f"Worker {worker_id}: No backends available")
                    await asyncio.sleep(5)
                    # Provider availability can change independently of job
                    # submission, so retain the short retry only in this state.
                    self._job_submitted_event.set()
                    continue

                # Log backends periodically (every ~10 seconds = 10 iterations)
                if worker_id == 0 and hasattr(self, '_last_backend_log'):
                    import time
                    if time.time() - self._last_backend_log > 10:
                        log.debug(f"Worker polling backends: {backend_names}")
                        self._last_backend_log = time.time()
                elif worker_id == 0:
                    import time
                    log.info(f"Worker polling backends: {backend_names}")
                    self._last_backend_log = time.time()

                # Get all profile databases
                profiles_dbs = self._get_all_jobs_dbs()
                if not profiles_dbs:
                    await asyncio.sleep(5)
                    self._job_submitted_event.set()
                    continue

                # Try each profile in round-robin order for fairness
                job_found = False
                for i in range(len(profiles_dbs)):
                    profile_idx = (last_profile_idx + i) % len(profiles_dbs)
                    profile_id, db = profiles_dbs[profile_idx]

                    # Try each backend for this profile
                    for backend_name in backend_names:
                        # Request next job from scheduler for this backend and profile
                        job = await self.scheduler.assign_next_job(backend_name, worker_id_str, profile_id=profile_id)

                        if job:
                            log.info(f"Worker {worker_id} processing job {job.id} (profile={profile_id}) on backend {backend_name}")
                            await self._process_job(job, profile_id=profile_id)
                            job_found = True
                            last_profile_idx = profile_idx + 1  # Start from next profile
                            break  # Process one job at a time

                    if job_found:
                        break

                if not job_found:
                    continue
                # Keep draining durable work without requiring another wake-up.
                self._job_submitted_event.set()

            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"Worker {worker_id} error: {e}", exc_info=True)
                await asyncio.sleep(5)

        log.info(f"Generation worker {worker_id} stopped")

    async def _insert_generated_file(self, output_path: str, session: AsyncSession, chat_item_id: int = None, generation_metadata: str = None, ephemeral_run_id: str = None) -> MediaItem:
        """
        Insert a generated file directly into the database with metadata already computed.

        For generated files, we compute metadata inline to avoid the latency of:
        1. IPC signaling to the ingestion worker (up to 1s)
        2. Ingestion worker re-reading the file we just wrote
        3. Polling loop waiting for metadata_status='completed'

        Uses the provided session - caller is responsible for commit.

        If the file already exists in the database (race condition with ingestion worker),
        we update the existing record instead of failing.

        Args:
            output_path: Path to the generated file
            session: Database session to use (caller commits)
            chat_item_id: Optional chat item ID to link to
            generation_metadata: Optional JSON string with generation metadata (for videos which can't embed metadata)
        """
        import os
        from pathlib import Path
        from datetime import datetime

        file_path = Path(output_path)
        stat_info = os.stat(output_path)

        # Determine file format from extension
        file_format = file_path.suffix.lstrip('.').lower() or 'png'
        is_video = file_format in ('mp4', 'webm', 'mov', 'avi', 'mkv')
        is_audio = file_format in ('mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg')

        # Hashing, ffprobe subprocess calls, and PIL decoding are all blocking
        # I/O/CPU work - run off the event loop so a slow video (double ffprobe
        # + whole-file hash) can't stall every other in-flight request.
        computed = await asyncio.to_thread(
            _compute_generated_file_metadata, output_path, is_video, is_audio, generation_metadata
        )
        file_hash = computed['file_hash']
        width = computed['width']
        height = computed['height']
        has_alpha = computed['has_alpha']
        duration = computed['duration']
        audio_sample_rate = computed['audio_sample_rate']
        audio_channels = computed['audio_channels']
        audio_bit_depth = computed['audio_bit_depth']
        audio_bitrate = computed['audio_bitrate']
        audio_codec = computed['audio_codec']
        megapixels = computed['megapixels']
        generation_metadata = computed['generation_metadata']

        # Check if the file was already inserted by the ingestion worker (race condition)
        existing_result = await session.execute(
            select(MediaItem).where(MediaItem.file_path == output_path)
            .order_by(MediaItem.id.desc()).limit(1)
        )
        media_item = existing_result.scalar_one_or_none()

        if media_item:
            # File already exists - update it with our generation-specific data
            log.info(f"Media item for {output_path} already exists (id={media_item.id}), updating with generation metadata")
            media_item.file_hash = file_hash
            media_item.file_size = stat_info.st_size
            media_item.width = width
            media_item.height = height
            media_item.has_alpha = has_alpha
            media_item.megapixels = megapixels
            if duration is not None:
                media_item.duration = duration
            if is_audio:
                media_item.audio_sample_rate = audio_sample_rate
                media_item.audio_channels = audio_channels
                media_item.audio_bit_depth = audio_bit_depth
                media_item.audio_bitrate = audio_bitrate
                media_item.audio_codec = audio_codec
            media_item.metadata_status = 'completed'
            media_item.metadata_processed_at = datetime.utcnow()
            media_item.metadata_config_version = get_config_version_manager().get_version('metadata')
            if chat_item_id:
                media_item.chat_item_id = chat_item_id
            if generation_metadata:
                media_item.generation_metadata = generation_metadata
            if ephemeral_run_id:
                media_item.ephemeral_run_id = ephemeral_run_id
                media_item.clip_status = 'skipped'
                media_item.face_detection_status = 'skipped'
            # Flush to ensure changes are written
            await session.flush()
        else:
            # Create new media item with metadata already completed (no ingestion worker needed)
            media_item = MediaItem(
                file_path=output_path,
                file_hash=file_hash,
                file_size=stat_info.st_size,
                file_format=file_format,
                created_date=datetime.utcfromtimestamp(stat_info.st_ctime),
                modified_date=datetime.utcfromtimestamp(stat_info.st_mtime),
                indexed_date=datetime.utcnow(),
                metadata_status='completed',  # Already done - no ingestion worker needed
                metadata_processed_at=datetime.utcnow(),
                metadata_config_version=get_config_version_manager().get_version('metadata'),
                width=width,
                height=height,
                has_alpha=has_alpha,
                megapixels=megapixels,
                duration=duration,
                # Audio-specific metadata (null for non-audio) so generated audio
                # is a first-class media item like imported library audio.
                audio_sample_rate=audio_sample_rate,
                audio_channels=audio_channels,
                audio_bit_depth=audio_bit_depth,
                audio_bitrate=audio_bitrate,
                audio_codec=audio_codec,
                # Link to chat if generated via chat system
                chat_item_id=chat_item_id,
                # For videos, we pass the generation metadata directly since it can't be embedded
                generation_metadata=generation_metadata,
                # One-shot flow-as-tool: born ephemeral, un-ingested, hard-deleted at run end.
                ephemeral_run_id=ephemeral_run_id,
                clip_status='skipped' if ephemeral_run_id else 'pending',
                face_detection_status='skipped' if ephemeral_run_id else 'pending',
            )

            session.add(media_item)
            # Flush to get the ID without committing - caller will commit
            await session.flush()
            log.info(f"Inserted generated media item {media_item.id} with metadata (no ingestion worker)")

        # Ephemeral media are never ingested or indexed — skip the worker signal entirely.
        if ephemeral_run_id:
            return media_item

        # Signal ingestion worker to process background tasks (CLIP, face detection, etc.)
        # This doesn't trigger a filesystem scan, just wakes the worker to process pending items
        # NOTE: Use a daemon thread instead of run_in_executor. The default executor blocks
        # on shutdown waiting for all threads, but multiprocessing.Event.set() can deadlock
        # if there are IPC issues. Daemon threads are killed on exit, avoiding the hang.
        try:
            from core.app import get_process_pending_event
            import threading
            process_pending_event = get_process_pending_event()
            if process_pending_event:
                def signal_ingestion():
                    try:
                        process_pending_event.set()
                    except Exception as e:
                        log.warning(f"Failed to signal ingestion worker: {e}")
                thread = threading.Thread(target=signal_ingestion, daemon=True)
                thread.start()
                # Don't wait for it - if it blocks, the daemon thread will be killed on exit
        except Exception as e:
            log.warning(f"Failed to signal ingestion worker: {e}")

        return media_item

    async def _find_chat_item_for_job(self, job_id: int, profile_id: str = None) -> Optional[int]:
        """Find the generation_grid chat item that contains this job ID.

        Args:
            job_id: The job ID to look for
            profile_id: Profile to search in (ChatItems are per-profile)
        """
        if profile_id is None:
            profile_id = get_current_profile()

        # ChatItems are stored in the profile's database
        async with self._get_db(profile_id).async_session_maker() as session:
            # Find all generation_grid items and check if they contain this job_id
            result = await session.execute(
                select(ChatItem).where(ChatItem.item_type == 'generation_grid')
            )
            grid_items = result.scalars().all()

            log.debug(f"Looking for job_id={job_id} in {len(grid_items)} generation_grid items (profile={profile_id})")

            for grid_item in grid_items:
                if grid_item.grid_layout:
                    try:
                        grid_data = json.loads(grid_item.grid_layout)
                        job_ids = grid_data.get('job_ids', [])
                        if job_id in job_ids:
                            log.debug(f"Found job_id={job_id} in grid_item.id={grid_item.id}")
                            return grid_item.id
                    except json.JSONDecodeError:
                        continue

            log.debug(f"job_id={job_id} not found in any generation_grid")
            return None

    async def _update_grid_with_media_id(self, job_id: int, media_id: int, profile_id: str = None):
        """Update the generation_grid chat item to include the media_id for a completed job.

        This allows the LLM to see the generated media IDs in subsequent conversation turns.
        """
        if profile_id is None:
            profile_id = get_current_profile()

        async with self._get_db(profile_id).async_session_maker() as session:
            # Find the generation_grid that contains this job_id
            result = await session.execute(
                select(ChatItem).where(ChatItem.item_type == 'generation_grid')
            )
            grid_items = result.scalars().all()

            for grid_item in grid_items:
                if grid_item.grid_layout:
                    try:
                        grid_data = json.loads(grid_item.grid_layout)
                        job_ids = grid_data.get('job_ids', [])
                        if job_id in job_ids:
                            # Found the grid - add media_id mapping
                            if 'media_ids' not in grid_data:
                                grid_data['media_ids'] = {}
                            grid_data['media_ids'][str(job_id)] = media_id

                            # Update the grid_layout
                            grid_item.grid_layout = json.dumps(grid_data)
                            await session.commit()

                            log.debug(f"Updated grid_item.id={grid_item.id} with job_id={job_id} -> media_id={media_id}")

                            # Broadcast update so frontend can refresh if needed
                            if self._websocket_manager:
                                await self._websocket_manager.broadcast("chat_item_updated", {
                                    "chat_id": grid_item.chat_id,
                                    "item": grid_item.to_dict()
                                })
                            return
                    except json.JSONDecodeError:
                        continue

            log.debug(f"Could not find generation_grid for job_id={job_id} to update with media_id={media_id}")

    async def _handle_batch_job_completion(
        self,
        job: GenerationJob,
        media_item: Optional["MediaItem"],
        profile_id: str
    ):
        if not job.batch_id:
            return
        key = (profile_id, job.batch_id)
        lock = self._batch_locks.get(key)
        if lock is None:
            lock = self._batch_locks[key] = asyncio.Lock()
        async with lock:
            with ProfileScope(profile_id):
                await self._handle_batch_job_completion_locked(job, media_item, profile_id)

    async def _handle_batch_job_completion_locked(
        self,
        job: GenerationJob,
        media_item: Optional["MediaItem"],
        profile_id: str
    ):
        """Handle completion of a job that is part of a batch.

        - If first job in batch: create output set with this result
        - If subsequent job: append to existing output set
        - If all jobs complete: broadcast batch_completed event
        """
        from structured_media import create_batch_output_set, append_to_set

        batch_id = job.batch_id
        if not batch_id:
            return

        log.info(f"Handling batch job completion: job_id={job.id}, batch_id={batch_id}")

        async with self._get_db(profile_id).async_session_maker() as jobs_session:
            # Find all jobs in this batch
            result = await jobs_session.execute(
                select(GenerationJob).where(GenerationJob.batch_id == batch_id)
            )
            batch_jobs = list(result.scalars().all())

            # The output can disappear between the worker commit and this
            # callback. Never append or broadcast the detached, deleted result.
            if media_item is not None:
                current = next((j for j in batch_jobs if j.id == job.id), None)
                if current is None or (not current.result_media_id and
                                       current.parameters == _scrubbed_batch_parameters(current.parameters)):
                    media_item = None
                else:
                    media_item = await jobs_session.get(MediaItem, current.result_media_id or media_item.id)
                    if media_item and media_item.deleted_at is not None:
                        media_item = None

            # Find the first job (has batch_total)
            first_job = next((j for j in batch_jobs if j.batch_total is not None), None)
            if not first_job:
                log.error(f"Batch {batch_id}: Could not find first job with batch_total")
                return

            batch_total = first_job.batch_total
            output_set_id = first_job.batch_output_set_id

            # Count completed and failed jobs
            completed_count = sum(1 for j in batch_jobs if j.status == 'completed')
            failed_count = sum(1 for j in batch_jobs if j.status in ('failed', 'cancelled'))
            # The response callback and one or more workers can all see a
            # terminal count. Only the first may finalize under the batch lock.
            settled = batch_pending_settlement(first_job) is False
            if settled and media_item is None:
                return
            ready = (completed_count + failed_count >= batch_total
                     and (profile_id, batch_id) not in self._pending_batch_responses)

            # Get batch metadata from first job's input data
            tool_id = first_job.tool_id or first_job.model_name
            try:
                params = json.loads(first_job.parameters)
                output_title = params.get('_batch_output_title')
                input_set_ids = params.get('_batch_input_set_ids')
                presentation_only = bool(params.get('_batch_presentation_only'))
            except (json.JSONDecodeError, TypeError):
                output_title = None
                input_set_ids = None
                presentation_only = False

            # Presentation-only (media-batch) grouping: the individual generated
            # assets stay in the library and grouping is a ToolView affordance.
            # Skip output-set creation / supersede entirely; only broadcast
            # grouped progress so the queue rail can show one batch card.
            if presentation_only:
                if self._websocket_manager:
                    await self._websocket_manager.broadcast('batch_job_completed', {
                        'profile_id': profile_id,
                        'batch_id': batch_id,
                        'job_id': job.id,
                        'result_media_id': media_item.id if media_item else None,
                        'output_set_id': None,
                        'completed': completed_count,
                        'failed': failed_count,
                        'total': batch_total,
                    })
                if ready and not settled:
                    if failed_count == 0:
                        batch_status = 'completed'
                    elif completed_count == 0:
                        batch_status = 'failed'
                    else:
                        batch_status = 'partial'
                    log.info(
                        f"Media-batch {batch_id}: all jobs done "
                        f"(completed={completed_count}, failed={failed_count}, total={batch_total})"
                    )
                    scrubbed_job_ids: List[int] = []
                    if failed_count > 0:
                        settled_ok, scrubbed_job_ids = await self._try_scrub_settled_batch_jobs(
                            profile_id=profile_id,
                            jobs_session=jobs_session,
                            batch_jobs=batch_jobs,
                        )
                        if not settled_ok:
                            log.info(
                                f"Media-batch {batch_id}: deferring settlement because a child job was concurrently retried"
                            )
                            return
                    if self._websocket_manager:
                        await self._websocket_manager.broadcast('batch_completed', {
                            'profile_id': profile_id,
                            'batch_id': batch_id,
                            'output_set_id': None,
                            'completed': completed_count,
                            'failed': failed_count,
                            'total': batch_total,
                            'status': batch_status,
                            'scrubbed_job_ids': scrubbed_job_ids,
                        })
                    await _finish_batch_settlement(jobs_session, first_job)
                return

            if media_item is not None:
                async with self._get_db(profile_id).async_session_maker() as media_session:
                    if output_set_id is None:
                        # First completed job - create the output set
                        log.info(f"Batch {batch_id}: Creating output set with first result (media_id={media_item.id})")

                        output_set = await create_batch_output_set(
                            session=media_session,
                            folder_path=job.folder_path,
                            batch_id=batch_id,
                            first_item_path=media_item.file_path,
                            title=output_title,
                        )
                        output_set_id = output_set.id

                        # Associate output set with project if job is project-scoped
                        if job.project_id:
                            from project_service import attach_media_to_project
                            await attach_media_to_project(media_session, job.project_id, output_set_id)
                            log.info(f"Batch {batch_id}: Attached output set {output_set_id} to project {job.project_id}")

                        # Store output_set_id on all batch jobs for reliability,
                        # in the same session as the set so SQLite sees one writer.
                        await media_session.execute(
                            update(GenerationJob)
                            .where(GenerationJob.batch_id == batch_id)
                            .values(batch_output_set_id=output_set_id)
                        )

                        log.info(f"Batch {batch_id}: Output set created with id={output_set_id}")

                        from telemetry import get_telemetry_client
                        get_telemetry_client().track("set_created", {
                            "count": batch_total or 1,
                            "actor": "system",
                        }, category="library")
                    else:
                        # Subsequent job - append to existing set
                        log.info(f"Batch {batch_id}: Appending result to output set (set_id={output_set_id}, media_id={media_item.id})")

                        await append_to_set(
                            session=media_session,
                            set_media_id=output_set_id,
                            new_item_path=media_item.file_path,
                        )

                    await media_session.commit()

            # Broadcast batch progress
            if self._websocket_manager:
                await self._websocket_manager.broadcast('batch_job_completed', {
                    'profile_id': profile_id,
                    'batch_id': batch_id,
                    'job_id': job.id,
                    'result_media_id': media_item.id if media_item else None,
                    'output_set_id': output_set_id,
                    'completed': completed_count,
                    'failed': failed_count,
                    'total': batch_total,
                })

            # Check if batch is complete
            if ready:
                # A worker commits its result before it takes this lock. Leave
                # creation of the first set to that worker if it is still due.
                if not output_set_id and completed_count:
                    result_ids = [j.result_media_id for j in batch_jobs if j.result_media_id]
                    if result_ids and await jobs_session.scalar(
                        select(MediaItem.id).where(MediaItem.id.in_(result_ids), MediaItem.deleted_at.is_(None)).limit(1)
                    ):
                        return
                log.info(f"Batch {batch_id}: All jobs complete. completed={completed_count}, failed={failed_count}, total={batch_total}")

                # Determine batch status
                if failed_count == 0:
                    batch_status = 'completed'
                elif completed_count == 0:
                    batch_status = 'failed'
                else:
                    batch_status = 'partial'

                # Reorder set items to match original input order
                if output_set_id and completed_count > 1:
                    try:
                        from structured_media import reorder_set_items

                        # Collect completed jobs with their batch indices and result paths
                        job_order_info = []
                        for bj in batch_jobs:
                            if bj.status == 'completed' and bj.result_media_id:
                                try:
                                    bj_params = json.loads(bj.parameters)
                                    batch_index = bj_params.get('_batch_index')
                                    if batch_index is not None:
                                        job_order_info.append((batch_index, bj.result_media_id))
                                except (json.JSONDecodeError, TypeError):
                                    pass

                        if job_order_info:
                            # Sort by batch index
                            job_order_info.sort(key=lambda x: x[0])
                            result_media_ids = [info[1] for info in job_order_info]

                            # Get file paths for result media items
                            async with self._get_db(profile_id).async_session_maker() as reorder_session:
                                result = await reorder_session.execute(
                                    select(MediaItem).where(MediaItem.id.in_(result_media_ids))
                                )
                                media_items_map = {m.id: m.file_path for m in result.scalars().all()}

                                # Build ordered paths list
                                ordered_paths = [media_items_map[mid] for mid in result_media_ids if mid in media_items_map]

                                if ordered_paths:
                                    await reorder_set_items(
                                        session=reorder_session,
                                        set_media_id=output_set_id,
                                        ordered_paths=ordered_paths,
                                    )
                                    log.info(f"Batch {batch_id}: Reordered output set to match input order")
                    except Exception as e:
                        log.error(f"Batch {batch_id}: Failed to reorder output set: {e}", exc_info=True)

                # A late worker may still have had a member to append and order.
                if settled:
                    return
                scrubbed_job_ids: List[int] = []
                if failed_count > 0:
                    settled_ok, scrubbed_job_ids = await self._try_scrub_settled_batch_jobs(
                        profile_id=profile_id,
                        jobs_session=jobs_session,
                        batch_jobs=batch_jobs,
                    )
                    if not settled_ok:
                        log.info(
                            f"Batch {batch_id}: deferring container finalization because a child job was concurrently retried"
                        )
                        return

                finalized_asset = None
                if output_set_id and completed_count:
                    finalized_asset = await self._finalize_batch_container_asset(
                        profile_id=profile_id,
                        batch_id=batch_id,
                        output_set_id=output_set_id,
                        batch_jobs=batch_jobs,
                    )

                # Smart title is now generated upfront at job submission time
                # (see routes/generation.py submit_batch_jobs)

                if self._websocket_manager:
                    await self._websocket_manager.broadcast('batch_completed', {
                        'profile_id': profile_id,
                        'batch_id': batch_id,
                        'output_set_id': output_set_id,
                        'completed': completed_count,
                        'failed': failed_count,
                        'total': batch_total,
                        'status': batch_status,
                        'result_asset_id': finalized_asset['asset_id'] if finalized_asset else None,
                        'expires_at': finalized_asset['expires_at'] if finalized_asset else None,
                        'scrubbed_job_ids': scrubbed_job_ids,
                    })
                await _finish_batch_settlement(jobs_session, first_job)

    async def _try_scrub_settled_batch_jobs(
        self,
        *,
        profile_id: str,
        jobs_session: AsyncSession,
        batch_jobs: list[GenerationJob],
    ) -> tuple[bool, list[int]]:
        """Atomically scrub failed/cancelled jobs in a settled batch before
        finalizing its container asset.

        Returns ``(settled_ok, scrubbed_job_ids)``. If any failed/cancelled
        child was concurrently retried (leaving failed/cancelled state), rolls
        back uncommitted scrubs and returns ``(False, [])`` so finalization and
        ``batch_completed`` are deferred until the retried child finishes.
        """
        scrubbed_job_ids: list[int] = []
        scrubbed_any = False
        for bj in batch_jobs:
            if bj.status not in ('failed', 'cancelled'):
                continue
            scrubbed = _scrubbed_batch_parameters(bj.parameters)
            if bj.parameters == scrubbed:
                scrubbed_job_ids.append(bj.id)
                continue
            if await _conditional_scrub_job_parameters(jobs_session, bj, scrubbed):
                scrubbed_any = True
                scrubbed_job_ids.append(bj.id)
                continue
            # Row changed after our snapshot read. Check latest committed state
            # in a fresh session to distinguish a concurrent retry from a
            # concurrent periodic-cleanup scrub.
            async with self._get_db(profile_id).async_session_maker() as check_session:
                latest = await check_session.get(GenerationJob, bj.id)
            if latest is None:
                continue
            if latest.status not in ('failed', 'cancelled'):
                await jobs_session.rollback()
                return False, []
            try:
                latest_params = json.loads(latest.parameters or '{}')
            except (json.JSONDecodeError, TypeError):
                latest_params = {}
            if isinstance(latest_params, dict) and latest_params.get('_scrubbed') is True:
                scrubbed_job_ids.append(bj.id)
                continue
            latest_scrubbed = _scrubbed_batch_parameters(latest.parameters)
            if await _conditional_scrub_job_parameters(jobs_session, latest, latest_scrubbed):
                scrubbed_any = True
                scrubbed_job_ids.append(bj.id)
            else:
                await jobs_session.rollback()
                return False, []
        if scrubbed_any:
            await jobs_session.commit()
            if scrubbed_job_ids and self._websocket_manager:
                await self._websocket_manager.broadcast(
                    "generation_jobs_scrubbed",
                    {
                        "profile_id": profile_id,
                        "job_ids": scrubbed_job_ids,
                    },
                )
        return True, scrubbed_job_ids

    async def _finalize_batch_container_asset(
        self,
        *,
        profile_id: str,
        batch_id: str,
        output_set_id: int,
        batch_jobs: list[GenerationJob],
    ) -> dict[str, Any]:
        """Commit the completed compatibility set as one normalized Asset."""
        ordered: list[tuple[int, int]] = []
        for job in batch_jobs:
            if job.status != 'completed' or not job.result_media_id:
                continue
            try:
                params = json.loads(job.parameters or '{}')
            except (json.JSONDecodeError, TypeError):
                params = {}
            ordered.append((params.get('_batch_index', job.id), job.result_media_id))
        ordered.sort(key=lambda pair: pair[0])
        member_ids = [media_id for _, media_id in ordered]

        async with self._get_db(profile_id).async_session_maker() as session:
            from asset_association_service import mirror_media_associations_to_asset
            from container_service import create_container_asset_from_media
            from database import MediaOwner

            container_media = await session.get(MediaItem, output_set_id)
            if container_media is None or container_media.deleted_at is not None:
                raise RuntimeError(f"Batch {batch_id} output container is unavailable")
            asset = await create_container_asset_from_media(
                session,
                media_id=output_set_id,
                container_type='set',
                members=[{'embedded_media_id': media_id} for media_id in member_ids],
                origin_type='generation_batch',
                origin_id=batch_id,
                idempotency_key=f'generation-batch:{batch_id}:container',
            )

            duration = next(
                (
                    parse_duration(job.auto_delete_duration)
                    for job in batch_jobs
                    if job.auto_delete_duration
                ),
                None,
            )
            completed_at = max(
                (job.completed_at for job in batch_jobs if job.completed_at),
                default=datetime.utcnow(),
            )
            asset.expires_at = completed_at + duration if duration else None
            await mirror_media_associations_to_asset(
                session, media_id=output_set_id, asset_id=asset.id
            )

            # ContainerRevision ownership is now authoritative. The provisional
            # batch root can be released without an ownerless gap.
            owners = list(
                await session.scalars(
                    select(MediaOwner).where(
                        MediaOwner.root_kind == 'batch',
                        MediaOwner.root_id == batch_id,
                        MediaOwner.deleted_at.is_(None),
                    )
                )
            )
            released_at = datetime.utcnow()
            for owner in owners:
                owner.deleted_at = released_at
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.batch_id == batch_id, GenerationJob.result_media_id.is_not(None))
                .values(result_asset_id=asset.id)
            )
            await session.commit()
            if asset.expires_at is not None:
                from utils.background_tasks import notify_asset_expiration_changed

                notify_asset_expiration_changed()
            return {
                'asset_id': asset.id,
                'expires_at': asset.expires_at.isoformat() if asset.expires_at else None,
            }

    async def _wait_for_metadata(self, media_id: int, profile_id: str = None, timeout: int = 30):
        """Wait for metadata processing to complete for a media item."""
        if profile_id is None:
            profile_id = get_current_profile()

        start_time = datetime.utcnow()

        while True:
            async with self._get_db(profile_id).async_session_maker() as session:
                result = await session.execute(
                    select(MediaItem).where(MediaItem.id == media_id)
                )
                media_item = result.scalar_one_or_none()

                if not media_item:
                    raise Exception(f"Media item {media_id} not found")

                if media_item.metadata_status == 'completed' and media_item.file_hash:
                    # Success - metadata is ready
                    return

                if media_item.metadata_status == 'failed':
                    raise Exception(f"Metadata processing failed for media item {media_id}")

                # Check timeout
                elapsed = (datetime.utcnow() - start_time).total_seconds()
                if elapsed > timeout:
                    raise Exception(f"Timeout waiting for metadata processing (media_id={media_id})")

                # Wait a bit before checking again
                await asyncio.sleep(0.5)

    async def _process_job(self, job: GenerationJob, profile_id: str):
        """
        Process a generation job via the provider system.

        All jobs are routed through providers (JsonRpcProvider for external tools,
        LightweightProvider for in-process tools, etc.).
        """
        from providers import ProviderRegistry, ExecutionResult
        from providers.base import ExecutionProgress, ResultDownloadError

        set_current_profile(profile_id)
        self._executing_jobs.add((profile_id, job.id))

        prompt_key = (profile_id, job.id, job.created_at)
        prompts = self._prompts.get(prompt_key)
        keep_prompts = False
        crop_path = None
        size_plan = None
        try:
            # Update status to processing
            # started_at identifies this execution attempt; finalization only
            # completes the job while the row is still this attempt.
            started_at = datetime.utcnow()
            async with self._get_db(profile_id).async_session_maker() as session:
                changed = await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id,
                           GenerationJob.status.in_(['queued', 'assigned', 'processing']))
                    .values(status='processing', started_at=started_at)
                )
                await session.commit()
                if not changed.rowcount:
                    return
            job.started_at = started_at

            job_dict = await self.get_job(job.id, profile_id=profile_id)

            if self._websocket_manager:
                await self._websocket_manager.broadcast('generation_job_started', {
                    'job': job_dict,
                    'generator_instance_id': job.generator_instance_id,

                })

            # Parse parameters — a single flat dict holding everything
            params = json.loads(job.parameters)
            if params.pop("_requires_prompt", False) and not prompts:
                raise ValueError("Original generation inputs are no longer available. Submit a new job.")
            task_type = getattr(job, 'task_type', 'text-to-image') or 'text-to-image'

            # Resolve lineage data from the flat params dict
            import time as _time
            _pre_gen_start = _time.time()
            lineage_data = await self._resolve_lineage(params, task_type, profile_id)
            log.debug(f"Job {job.id}: TIMING - _resolve_lineage: {(_time.time() - _pre_gen_start)*1000:.0f}ms")

            # Generate output filename
            if task_type in ["image-to-video", "text-to-video", "video-to-video", "upscale-video", "video-stitch", "video-extend"]:
                file_extension = ".mp4"
            elif task_type in ("text-to-audio", "text-to-music", "text-to-speech", "audio-to-audio"):
                file_extension = ".flac"
            else:
                file_extension = ".png"
            filename = f"gen_job_{job.id}{file_extension}"
            output_path = os.path.join(job.folder_path, filename)
            os.makedirs(job.folder_path, exist_ok=True)

            # =====================================================================
            # PROVIDER-BASED EXECUTION
            # =====================================================================
            # Route to provider based on tool_id or fall back to legacy path

            full_tool_id = job.tool_id
            registry = ProviderRegistry.get_instance()

            # Find provider and tool
            provider = None
            tool_id_in_provider = None

            if full_tool_id:
                # Provider disconnect/unregister can mutate registry._providers while
                # a job is being processed; iterate a snapshot to avoid runtime errors.
                provider_items = list(registry._providers.items())
                for pid, p in provider_items:
                    if full_tool_id.startswith(f"{pid}:"):
                        tool_id_in_provider = full_tool_id[len(pid) + 1:]
                        tool = await p.get_tool(tool_id_in_provider)
                        if tool:
                            provider = p
                            break

            if not provider:
                # Legacy fallback: construct tool_id from backend_name/model_name/task_type
                # This handles jobs submitted before the provider refactor
                backend_name = job.backend_name or job.generator_name
                provider_id = f"builtin:{backend_name.lower()}"
                provider = registry._providers.get(provider_id)

                if provider:
                    # Build tool_id: task_type:model_slug
                    model_slug = job.model_name.lower().replace(" ", "-").replace("_", "-")
                    tool_id_in_provider = f"{task_type}:{model_slug}"
                    tool = await provider.get_tool(tool_id_in_provider)
                    if not tool:
                        raise ValueError(f"Tool not found: {tool_id_in_provider} in {provider_id}")
                else:
                    raise ValueError(f"Provider not found for backend: {backend_name}")

            # Build the single parameters dict sent to the provider from the
            # stored flat job params. Filter out Stimma-internal parameters that
            # should never be sent to providers.
            internal_params = {'inspired_by_media_id', '_disconnect_retries'}
            crop_shape = params.pop('_start_frame_crop_shape', None)
            size_request = params.pop(SIZING_PARAM, None)
            exec_params = {k: v for k, v in params.items() if k not in internal_params}
            if prompts:
                prompts.restore(exec_params)

            # Add tool_id for metadata embedding
            if job.tool_id:
                exec_params['tool_id'] = job.tool_id

            # Resolve any media IDs to file paths
            # This is needed for external providers that receive media IDs from agent plans
            async with self._get_db(profile_id).async_session_maker() as resolve_session:
                if crop_shape:
                    first, *others = exec_params['input_images']
                    source = await self._resolve_media_id_to_path(resolve_session, coerce_media_ref(first))
                    if not source or not os.path.isfile(source):
                        raise ValueError(f"Start frame {first} is no longer available")
                    exec_params['input_images'] = [source, *others]
                exec_params = await self._resolve_media_ids_in_params(resolve_session, exec_params)
                resolved_sidecars = exec_params.pop("_media_sidecars", None)
                tool_schema = getattr(tool, "parameter_schema", None) if tool else None
                exec_params = await self._resolve_nested_media_ids(
                    resolve_session,
                    exec_params,
                    tool_schema,
                    existing_sidecars=resolved_sidecars,
                )

            if crop_shape:
                source, *other_images = exec_params['input_images']
                try:
                    crop_path = start_frame_crops.new_crop_path(profile_id)
                    await start_frame_crops.prepare_crop(source, crop_shape, crop_path)
                except (OSError, ValueError, RuntimeError) as exc:
                    log.warning("start-frame preparation failed; using original", job_id=job.id, error=str(exc))
                else:
                    exec_params['input_images'] = [str(crop_path), *other_images]

            # Fixed-size and envelope image models: request a native size,
            # fitting the frame to it when the first image is the edit base.
            if size_request and 'video' not in task_type and 'audio' not in task_type:
                size_plan = await job_sizing.plan_job_size(
                    tool_schema, size_request, exec_params, profile_id)

            # Structured media params (keyframes, …) join the direct-input lineage.
            nested = await self._nested_lineage(params, tool_schema, profile_id)
            if nested["source_inputs"]:
                lineage_data["source_inputs"] = list(lineage_data["source_inputs"]) + nested["source_inputs"]
                lineage_data["lineage_trace"] = self._merge_lineage_traces(
                    lineage_data["lineage_trace"], nested["lineage_trace"])

            # Built-in filters are media-agnostic: a filter applied to a video
            # must emit a video, not a .png. The output extension is normally
            # keyed off task_type, but "filter" is shared by image and video —
            # so re-derive it here from the now-resolved input path.
            if task_type == 'filter':
                from utils.query_builder import VIDEO_FORMATS
                first_input = (exec_params.get('input_images') or [None])[0]
                if isinstance(first_input, str) and Path(first_input).suffix.lstrip('.').lower() in VIDEO_FORMATS:
                    output_path = os.path.join(job.folder_path, f"gen_job_{job.id}.mp4")

            # Execute via provider
            # Note: JSON-RPC providers don't accept output_path - they return output_data instead
            log.info(f"Job {job.id}: Executing via provider {provider.provider_id}, tool {tool_id_in_provider}")
            exec_result = None

            # Check if provider accepts output_path (builtin) or returns output_data (external/jsonrpc)
            is_builtin = provider.provider_type == "builtin"

            # Use job ID as request_id for cancellation support
            request_id = f"job-{self._get_db(profile_id).db_guid}-{job.id}"

            # Live progress fan-out to the UI. Transient — never persisted.
            # Numeric-only ticks are coalesced; ticks carrying a preview frame
            # always go through (providers already throttle frames upstream).
            _last_progress_broadcast = 0.0

            async def _broadcast_progress(p: ExecutionProgress):
                nonlocal _last_progress_broadcast
                self._job_progress_at[(profile_id, job.id)] = time.monotonic()
                if not self._websocket_manager:
                    return
                now = time.monotonic()
                # Decide about the preview BEFORE the throttle: a frame we're
                # going to discard must not also buy the tick an exemption
                # from coalescing (that would flood clients with payload-free
                # progress against a provider that streams frames anyway).
                from config import get_settings
                _s = get_settings()
                _want_preview = (
                    _s.show_video_generation_previews
                    if "video" in (task_type or "")
                    else _s.show_image_generation_previews
                )
                has_preview = bool(p.preview_data) and _want_preview
                if not has_preview and now - _last_progress_broadcast < 0.2:
                    return
                _last_progress_broadcast = now
                payload = {
                    'job_id': job.id,
                    'generator_instance_id': job.generator_instance_id,
                    'progress': p.progress,
                    'stage': p.stage,
                }
                if has_preview:
                    import base64 as _b64
                    payload['preview_b64'] = _b64.b64encode(p.preview_data).decode('ascii')
                    payload['preview_mime'] = p.preview_mime or 'image/jpeg'
                await self._websocket_manager.broadcast('generation_job_progress', payload)

            # A cancel while the job was prepared (tool, inputs, crop) keeps it from
            # the provider: its state is read afresh right before. The guard bridges
            # that read and the provider call (cancel_job sets it after its commit,
            # possibly while the status-check session is closing), and the provider
            # asks again before it starts the run.
            guard = asyncio.Event()
            self._dispatch_guards[(profile_id, job.id)] = guard

            async def still_active() -> bool:
                if guard.is_set():
                    return False
                async with self._get_db(profile_id).async_session_maker() as session:
                    active = await session.scalar(select(GenerationJob.id).where(
                        GenerationJob.id == job.id, GenerationJob.status == 'processing',
                        GenerationJob.started_at == started_at))
                return bool(active) and not guard.is_set()

            if not await still_active():
                log.info("job canceled before it reached the provider", job_id=job.id)
                return

            from providers.base import execution_wanted
            wanted_token = execution_wanted.set(still_active)
            try:
                if is_builtin:
                    # Builtin providers write directly to output_path
                    async for progress_or_result in provider.execute(
                        tool_id=tool_id_in_provider,
                        parameters=exec_params,
                        output_path=output_path,
                        request_id=request_id,
                    ):
                        if isinstance(progress_or_result, ExecutionResult):
                            exec_result = progress_or_result
                        elif isinstance(progress_or_result, ExecutionProgress):
                            await _broadcast_progress(progress_or_result)
                else:
                    # External providers (JSON-RPC, etc.) return output_data, we write to output_path
                    async for progress_or_result in provider.execute(
                        tool_id=tool_id_in_provider,
                        parameters=exec_params,
                        output_path=output_path,
                        request_id=request_id,
                    ):
                        if isinstance(progress_or_result, ExecutionResult):
                            exec_result = progress_or_result
                        elif isinstance(progress_or_result, ExecutionProgress):
                            await _broadcast_progress(progress_or_result)
            finally:
                execution_wanted.reset(wanted_token)

            if not exec_result:
                raise ValueError("Provider did not return a result")

            if not exec_result.success:
                raise ValueError(exec_result.error or "Execution failed")

            # Check if job was cancelled during execution
            async with self._get_db(profile_id).async_session_maker() as session:
                result = await session.execute(
                    select(GenerationJob.status).where(GenerationJob.id == job.id)
                )
                current_status = result.scalar_one_or_none()
                if current_status == 'cancelled':
                    log.info(f"Job {job.id}: Discarding result - job was cancelled during execution")
                    # Clean up output file if it was written (builtin providers write directly)
                    if os.path.exists(output_path):
                        try:
                            os.remove(output_path)
                            log.debug(f"Job {job.id}: Removed cancelled job output file")
                        except Exception as e:
                            log.warning(f"Job {job.id}: Failed to remove output file: {e}")
                    return  # Don't import or process results

            # Handle output - JSON-RPC providers return output_data, others write to output_path
            actual_output_path = output_path
            if exec_result.output_data:
                # STP asset IDs carry the provider's real output extension.
                # Preserve it so MP3/JSON outputs are not mislabeled by the
                # task-type fallback chosen before the remote call completed.
                output_path = preserve_remote_output_suffix(output_path, exec_result.metadata)
                actual_output_path = output_path
                # Write the downloaded asset data to the output path
                from config_writer import atomic_write

                def write_output():
                    with atomic_write(Path(output_path), "wb") as handle:
                        handle.write(exec_result.output_data)

                await asyncio.to_thread(write_output)
                log.info(f"Job {job.id}: Wrote {len(exec_result.output_data)} bytes to {output_path}")
            elif exec_result.metadata.get("output_path"):
                actual_output_path = exec_result.metadata.get("output_path")

            # A successful execution with no output file cannot be finalized —
            # post-processing would fail on ingest with a bare ENOENT. This is
            # the shape of a metadata-only tool (e.g. detect-objects) routed
            # through the queue; those run in-process via the agent instead.
            if not os.path.exists(actual_output_path):
                raise ValueError(
                    f"Tool produced no media output (expected {os.path.basename(actual_output_path)}). "
                    "Metadata-only tools cannot run through the generation queue."
                )

            if size_plan:
                if size_plan.output_crop:
                    await asyncio.to_thread(job_sizing.crop_output, actual_output_path, size_plan)
                # Record the size of the file as saved, not the planned one, so
                # the metadata agrees with the image whatever the provider sent.
                saved = await asyncio.to_thread(job_sizing.image_size, actual_output_path)
                if saved:
                    params['width'], params['height'] = saved

            # Legacy compatibility: create a result-like object for post-processing
            class ResultCompat:
                pass
            result = ResultCompat()
            result.generation_time = exec_result.generation_time
            result.actual_seed = exec_result.actual_seed
            result.output_path = actual_output_path
            if hasattr(exec_result, 'workflow'):
                result.comfy_workflow = exec_result.workflow

            # GPU compute is done and the output is written. Stamp completion time
            # HERE (at GPU-done) rather than at the end of post-processing, so the
            # job's completed_at / computeMs reflect pure compute, not the detached
            # post-processing tail that overlaps the next generation.
            completed_at = datetime.utcnow()

            # Detach post-processing (DB writes, metadata embed, broadcasts) so the
            # GPU never idles through it. Spawn FIRST so the job is counted as
            # "finalizing" (GPU-free) before we ask for more work, otherwise the
            # per-client capacity check would still see it as a running job and
            # refuse to dispatch the next one.
            self._spawn_finalize(job, profile_id, result, output_path, params,
                                 task_type, lineage_data, exec_result, provider,
                                 completed_at)
            keep_prompts = True  # The detached finalizer owns cleanup now.

            # Free the backend slot and ask forever-mode clients for the next job
            # NOW so the next generation starts immediately.
            if job.backend_name:
                await self.scheduler.on_job_completed(job.id, job.backend_name, profile_id)
                await self._fill_available_slots(job.backend_name)
            return

        except Exception as e:
            error_msg = str(e)

            is_disconnect_error = not isinstance(e, ResultDownloadError) and any(
                phrase in error_msg.lower()
                for phrase in ('not connected', 'disconnected', 'connection lost')
            )
            if is_disconnect_error:
                status = await self._settle_disconnected_job(job.id, profile_id, error_msg)
                keep_prompts = status == "queued"
            else:
                if prompts:
                    error_msg = prompts.rules.error(error_msg)
                # Check if job was already cancelled (race condition with cancel_job)
                async with self._get_db(profile_id).async_session_maker() as session:
                    result = await session.execute(
                        select(GenerationJob.status).where(GenerationJob.id == job.id)
                    )
                    current_status = result.scalar_one_or_none()

                if current_status == 'cancelled':
                    # Job was cancelled - don't treat as failure, just clean up
                    log.info(f"Job {job.id} was cancelled, skipping failure handling")
                    if job.backend_name:
                        await self.scheduler.on_job_completed(job.id, job.backend_name, profile_id)
                        await self._fill_available_slots(job.backend_name)
                else:
                    # Mark job as failed (in the job's profile database)
                    log.error(
                        "generation job failed",
                        exc_info=not prompts,
                        job_id=job.id,
                        backend_name=job.backend_name,
                        generator_instance_id=job.generator_instance_id,
                        error=error_msg,
                    )

                    async with self._get_db(profile_id).async_session_maker() as session:
                        await session.execute(
                            update(GenerationJob)
                            .where(GenerationJob.id == job.id)
                            .values(
                                status='failed',
                                completed_at=datetime.utcnow(),
                                error=error_msg,
                                **_discard_unrepeatable_inputs(job),
                            )
                        )
                        await session.commit()

                    # Broadcast job failed event (with generator_instance_id for targeted delivery)
                    job_dict = await self.get_job(job.id, profile_id=profile_id)
                    if self._websocket_manager:
                        await self._websocket_manager.broadcast('generation_job_failed', {
                            'job': job_dict,
                            'generator_instance_id': job.generator_instance_id,
        
                        })

                    if job.batch_id:
                        await self._handle_batch_job_completion(job, None, profile_id)

                    # Track failure telemetry: categorical errorType + errorHash
                    # only — the raw error text never egresses.
                    from telemetry import get_telemetry_client
                    from telemetry_props import classify_tool_error, error_hash
                    from pipeline_telemetry import tool_job_props, emit_pipeline_settled
                    get_telemetry_client().track("tool_failed", {
                        **tool_job_props(job),
                        "errorType": classify_tool_error(error_msg),
                        "errorHash": error_hash(error_msg),
                    }, category="generation")
                    emit_pipeline_settled(
                        job, "failed",
                        completed_at=datetime.utcnow(),
                        error_message=error_msg,
                    )

                    # Notify scheduler that job is complete (even if failed)
                    if job.backend_name:
                        await self.scheduler.on_job_completed(job.id, job.backend_name, profile_id)
                        # Request more work from forever mode clients if capacity available
                        await self._fill_available_slots(job.backend_name)

        finally:
            if not keep_prompts:
                self._prompts.pop(prompt_key, None)
            if crop_path is not None:
                start_frame_crops.discard(crop_path)
            if size_plan is not None and size_plan.prepared_path is not None:
                start_frame_crops.discard(size_plan.prepared_path)
            try:
                await self._cleanup_consumed_upload_files(profile_id, job.id, params if "params" in locals() else None)
            except Exception as cleanup_exc:
                log.debug(f"Job {job.id}: Consumed upload cleanup skipped: {cleanup_exc}")
            self._job_progress_at.pop((profile_id, job.id), None)
            self._executing_jobs.discard((profile_id, job.id))
            # Clear thread profile context
            set_thread_profile(None)

    async def _cleanup_consumed_upload_files(
        self,
        profile_id: str,
        job_id: int,
        params: dict | None,
    ) -> None:
        """Delete ephemeral per-job mask files in upload_directory once no active job needs them."""
        if not isinstance(params, dict):
            return
        mask_val = params.get("mask")
        resolved = _uploaded_mask(mask_val)
        if resolved is None or not resolved.is_file():
            return

        # Keep the file if this job was re-queued (e.g., transient disconnect) or
        # another pending/running job references the exact same upload path.
        async with self._get_db(profile_id).async_session_maker() as session:
            active_params = list(
                await session.scalars(
                    select(GenerationJob.parameters).where(
                        GenerationJob.status.in_(["pending", "queued", "assigned", "processing", "running"]),
                        GenerationJob.id != job_id,
                    )
                )
            )
            own_status = await session.scalar(
                select(GenerationJob.status).where(GenerationJob.id == job_id)
            )
        if own_status in ("pending", "queued", "assigned"):
            return
        for raw in active_params:
            if _uploaded_mask(decode_metadata(raw).get("mask")) == resolved:
                return
        try:
            resolved.unlink(missing_ok=True)
        except OSError:
            pass

    def _spawn_finalize(self, job, profile_id, result, output_path, params,
                        task_type, lineage_data, exec_result, provider, completed_at):
        """Run a finished job's post-processing without blocking the worker.

        The GPU slot is freed before this is called, so the worker is free to
        pick up the next job. We keep a reference to the task so it isn't
        garbage-collected before it finishes. ``completed_at`` is the GPU-done
        timestamp, passed in so completion time isn't inflated by this tail.
        """
        gid = job.generator_instance_id
        if gid:
            self._finalizing_per_client[gid] = self._finalizing_per_client.get(gid, 0) + 1

        task = asyncio.create_task(
            self._finalize_job_safe(
                job, profile_id, result, output_path, params,
                task_type, lineage_data, exec_result, provider, completed_at
            )
        )
        self._finalize_tasks.add(task)

        def _on_finalize_done(t, gid=gid):
            self._finalize_tasks.discard(t)
            if gid and self._finalizing_per_client.get(gid):
                self._finalizing_per_client[gid] -= 1
                if self._finalizing_per_client[gid] <= 0:
                    self._finalizing_per_client.pop(gid, None)

        task.add_done_callback(_on_finalize_done)

    async def _await_finalizers(self):
        """Await all in-flight detached post-processing tails.

        Used by tests (to keep job processing deterministic) and shutdown (to
        avoid dropping post-processing for a just-finished generation).
        """
        while self._finalize_tasks:
            await asyncio.gather(*list(self._finalize_tasks), return_exceptions=True)

    async def _finalize_job_safe(self, job, profile_id, result, output_path, params,
                                 task_type, lineage_data, exec_result, provider, completed_at):
        """Error-isolating wrapper for the detached post-processing tail.

        Post-processing runs after the GPU slot is freed, so a failure here must
        NOT requeue the job (the generation already succeeded). We just mark the
        job failed and notify clients.
        """
        set_current_profile(profile_id)
        try:
            await self._finalize_job(
                job, profile_id, result, output_path, params,
                task_type, lineage_data, exec_result, provider, completed_at
            )
        except Exception as e:
            prompts = self._prompts.get((profile_id, job.id, job.created_at))
            error = prompts.rules.error(str(e)) if prompts else str(e)
            log.error("post-processing failed", job_id=job.id, error=error, exc_info=not prompts)
            try:
                async with self._get_db(profile_id).async_session_maker() as session:
                    changed = await session.execute(
                        update(GenerationJob)
                        .where(*_same_attempt(job))
                        .values(
                            status='failed',
                            completed_at=completed_at,
                            error=f"post-processing failed: {error}",
                            **_discard_unrepeatable_inputs(job),
                        )
                    )
                    await session.commit()
                # A job that already completed or was cancelled keeps its status.
                if not changed.rowcount:
                    return
                if self._websocket_manager:
                    job_dict = await self.get_job(job.id, profile_id=profile_id)
                    await self._websocket_manager.broadcast('generation_job_failed', {
                        'job': job_dict,
                        'generator_instance_id': job.generator_instance_id,
                    })
                if job.batch_id:
                    await self._handle_batch_job_completion(job, None, profile_id)
            except Exception:
                log.exception("failed to mark job failed after post-proc error", job_id=job.id)
        finally:
            self._prompts.pop((profile_id, job.id, job.created_at), None)
            set_thread_profile(None)

    async def _finalize_job(self, job, profile_id, result, output_path, params,
                            task_type, lineage_data, exec_result, provider, completed_at):
        """Post-processing tail for a completed generation: persist the media
        item, record lineage, embed metadata, mark the job complete, and notify
        clients. Detached from the worker so the GPU is not idle during it.

        ``completed_at`` is stamped at GPU-done by the caller, so the recorded
        completion time and computeMs telemetry exclude this tail's duration.
        """
        # =====================================================================
        # POST-PROCESSING
        # =====================================================================

        # Look up chat_item_id by finding the generation_grid that contains this job
        # This will be None for non-chat generation, which is fine
        import time as _time
        _post_gen_start = _time.time()
        # Jobs with tool_id are from standalone tool pages, not chat - skip the lookup
        if job.tool_id:
            chat_item_id = None
        else:
            try:
                chat_item_id = await self._find_chat_item_for_job(job.id, profile_id=profile_id)
            except Exception as e:
                log.warning(f"Job {job.id}: Error looking up chat_item_id: {e}")
                chat_item_id = None
        log.debug(f"Job {job.id}: TIMING - _find_chat_item_for_job: {(_time.time() - _post_gen_start)*1000:.0f}ms")

        # Build generation_metadata through the ONE canonical builder
        # (generation_metadata.build_generation_metadata) so every task type —
        # image, video, upscale, stitch, extend, and anything added later — stores
        # the identical shape. No per-task branches: parameters is just the raw
        # job params minus internal keys, plus the resolved seed and wall time.
        # See generation_metadata.py for why this is centralized.
        original_params = dict(params)
        if _uploaded_mask(original_params.get("mask")):
            original_params.pop("mask")

        inspired_by = None
        _inspired_by_id = params.get('inspired_by_media_id')
        if _inspired_by_id:
            try:
                inspired_by = {"media_id": int(_inspired_by_id)}
            except (TypeError, ValueError):
                inspired_by = None

        from media_sidecars import input_usage_note
        prompts = self._prompts.get((profile_id, job.id, job.created_at))
        usage = exec_result.metadata.get("input_usage")
        if prompts and usage:
            # A provider's fallback reason may echo text from the request.
            usage = prompts.rules.record(usage)
        metadata = build_generation_metadata(
            task_type=task_type,
            tool_id=job.tool_id,
            generator=job.backend_name or job.generator_name,
            model=job.model_name,
            prompt=original_params.get('prompt', ''),
            negative_prompt=original_params.get('negative_prompt', ''),
            parameters=build_parameters(
                original_params,
                seed=resolve_recorded_seed(
                    original_params.get('seed'),
                    getattr(result, 'actual_seed', None),
                ),
                generation_time=getattr(result, 'generation_time', None),
            ),
            prompt_metadata=original_params.get('prompt_metadata'),
            source_inputs=lineage_data.get('source_inputs', []),
            lineage_trace=lineage_data.get('lineage_trace', []),
            inspired_by=inspired_by,
            extra={k: v for k, v in {
                "input_usage": usage,
                "input_usage_note": input_usage_note(usage),
                "prompt_program": original_params.get("prompt_program"),
                "prompt_direct": original_params.get("prompt_direct"),
            }.items() if v} or None,
        )
        generation_metadata_json = json.dumps(metadata)
        log.debug(f"Job {job.id}: Built generation_metadata for {provider.provider_id}")

        # One-shot flow-as-tool: this generation's media is ephemeral — keep it out of
        # lineage / markers / project / websocket; it is hard-deleted when the run ends.
        ephemeral_run_id = params.get('_ephemeral_run_id')

        # ALL post-generation database operations in ONE session to avoid lock contention
        # This is critical for SQLite - multiple sessions competing for write locks cause deadlocks
        _t0 = _time.time()
        staged_sources: list[str] = [output_path]
        staged_compat_paths: list[str] = []
        staged_cas_keys: list[str] = []

        async def _cleanup_uncommitted() -> None:
            from storage_service import object_path
            from database import StorageObject

            for src in staged_sources:
                try:
                    Path(src).unlink(missing_ok=True)
                except OSError:
                    pass
            for compat in staged_compat_paths:
                try:
                    p = Path(compat)
                    if p.is_dir():
                        import shutil as _shutil
                        await asyncio.to_thread(_shutil.rmtree, p, True)
                    else:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
            if staged_cas_keys:
                try:
                    async with self._get_db(profile_id).async_session_maker() as check_session:
                        for key in dict.fromkeys(staged_cas_keys):
                            ref = await check_session.scalar(
                                select(StorageObject.id).where(
                                    StorageObject.object_key == key,
                                ).limit(1)
                            )
                            if ref is None:
                                target = object_path(profile_id, key)
                                try:
                                    if target.is_dir():
                                        import shutil as _shutil
                                        await asyncio.to_thread(_shutil.rmtree, target, True)
                                    else:
                                        target.unlink(missing_ok=True)
                                except OSError:
                                    pass
                except Exception as exc:
                    log.warning(f"Job {job.id}: failed to clean rolled-back CAS files: {exc}")

        committed = False
        try:
            async with self._get_db(profile_id).async_session_maker() as session:
                # Insert file directly into the profile's database
                persistent_job = await session.get(GenerationJob, job.id)
                media_item = await session.get(MediaItem, persistent_job.result_media_id) if persistent_job and persistent_job.result_media_id else None
                primary_created = media_item is None
                if media_item is None:
                    media_item = await self._insert_generated_file(
                        output_path,
                        session=session,
                        chat_item_id=chat_item_id,
                        generation_metadata=generation_metadata_json,
                        ephemeral_run_id=ephemeral_run_id,
                    )
                    # The source may have been purged while the provider ran.
                    # Check after the insert holds the write transaction, so a
                    # late result cannot restore a deleted path or reference.
                    inputs = metadata["source_inputs"]
                    refs = {coerce_media_ref(s.get("media_id")) for s in inputs}
                    if inspired_by:
                        refs.add(inspired_by["media_id"])
                    refs.discard(None)
                    missing = refs - await existing_media_ids(session, refs)
                    if missing:
                        paths = {s["file_path"] for s in inputs if isinstance(s.get("file_path"), str)
                                 and coerce_media_ref(s.get("media_id")) in missing}
                        scrub_lineage(metadata, {mid: {} for mid in missing}, paths)
                        generation_metadata_json = media_item.generation_metadata = json.dumps(metadata)
                log.debug(f"Job {job.id}: TIMING - _insert_generated_file: {(_time.time() - _t0)*1000:.0f}ms")
                log.debug(f"Job {job.id}: Inserted media item {media_item.id} directly (chat_item_id={chat_item_id}, profile_id={profile_id})")

                if not ephemeral_run_id:
                    from storage_service import stage_managed_media
                    staged_storage = await stage_managed_media(
                        session,
                        media=media_item,
                        profile_id=profile_id,
                        remove_source=True,
                    )
                    if primary_created:
                        staged_compat_paths.append(media_item.file_path)
                        if staged_storage and staged_storage.object_key:
                            staged_cas_keys.append(staged_storage.object_key)

                from media_sidecars import attach_sidecars
                output_records = getattr(exec_result, "outputs", [])
                if output_records:
                    attached = await attach_sidecars(session, media=media_item, sidecars=output_records[0].sidecars, profile_id=profile_id)
                    for sc_row in attached or []:
                        if getattr(sc_row, "storage_object_id", None):
                            from database import StorageObject
                            sc_storage = await session.get(StorageObject, sc_row.storage_object_id)
                            if sc_storage and sc_storage.object_key:
                                staged_cas_keys.append(sc_storage.object_key)
                # Record lineage relationships to media_lineage table
                _t1 = _time.time()
                if not ephemeral_run_id:
                    await self._record_lineage(media_item.id, lineage_data.get('source_inputs', []), task_type, session)
                log.debug(f"Job {job.id}: TIMING - _record_lineage: {(_time.time() - _t1)*1000:.0f}ms")

                # The elements the job ran with (ToolView sends them as _elements).
                if not ephemeral_run_id and params.get('_elements'):
                    try:
                        from elements.lineage import record_job_elements
                        await record_job_elements(session, media_item.id, params)
                    except Exception as e:
                        log.warning(f"Job {job.id}: could not record element lineage: {e}")

                # Record inspiration lineage if inspired_by_media_id is present
                # This adds an additional row (not replacing derived lineage) to track inspiration source
                inspired_by_media_id = metadata.get('inspired_by', {}).get('media_id')
                if inspired_by_media_id and not ephemeral_run_id:
                    session.add(MediaLineage(
                        media_id=media_item.id,
                        source_media_id=int(inspired_by_media_id),
                        source_order=99,  # High order to not conflict with derived lineage entries
                        task_type=task_type,
                        relationship_type='inspired',
                    ))
                    log.info(f"Job {job.id}: Recorded inspiration lineage from media {inspired_by_media_id}")

                # Propagate tool lineage (denormalized tool chain for filtering)
                _t1 = _time.time()
                source_ids = [s.get('media_id') for s in lineage_data.get('source_inputs', []) if s.get('media_id')]
                if not ephemeral_run_id:
                    await propagate_tool_lineage(session, media_item.id, source_ids, job.tool_id)
                log.debug(f"Job {job.id}: TIMING - propagate_tool_lineage: {(_time.time() - _t1)*1000:.0f}ms")

                # NOTE: generation_metadata is now built in full (lineage + tool_id +
                # generator/model) via build_generation_metadata BEFORE insertion for
                # every task type, so the old image-only post-insertion overlay that
                # re-stamped lineage here has been removed — it was redundant and was
                # itself a source of image/video drift.

                # Calculate the Asset expiration if configured. Media has no
                # independent auto-delete lifecycle; it is retained by roots and
                # collected only after the final owner is permanently removed.
                _t1 = _time.time()
                auto_delete_at = None
                log.debug(f"Job {job.id}: auto_delete_duration = {repr(job.auto_delete_duration)}, media_item.id = {media_item.id}")
                if job.auto_delete_duration:
                    duration = parse_duration(job.auto_delete_duration)
                    log.debug(f"Job {job.id}: parsed duration = {repr(duration)}")
                    if duration:
                        auto_delete_at = completed_at + duration
                        log.debug(f"Job {job.id}: Setting Asset expiration = {auto_delete_at.isoformat()} (completed_at={completed_at.isoformat()}, duration={job.auto_delete_duration})")
                else:
                    log.debug(f"Job {job.id}: NO auto_delete_duration set, skipping auto_delete_at")
                log.debug(f"Job {job.id}: TIMING - auto_delete handling: {(_time.time() - _t1)*1000:.0f}ms")

                # Set tool_id and preset_id for provenance tracking
                if job.tool_id:
                    media_item.tool_id = job.tool_id
                if job.preset_id:
                    media_item.preset_id = job.preset_id

                # Associate generated media with project if job is project-scoped
                if job.project_id and not ephemeral_run_id:
                    from project_service import attach_media_to_project
                    await attach_media_to_project(session, job.project_id, media_item.id)
                    log.info(f"Job {job.id}: Attached media {media_item.id} to project {job.project_id}")

                # The invocation, not the tool, decides whether this output is a
                # durable Asset or provisional/context/container-owned Media.
                persistent_job = await session.get(GenerationJob, job.id, populate_existing=True)
                if persistent_job is None:
                    raise RuntimeError(f"Generation job {job.id} disappeared before finalization")
                from result_disposition_service import finalize_generation_output
                await finalize_generation_output(
                    session,
                    job=persistent_job,
                    media=media_item,
                    expires_at=auto_delete_at,
                )

                output_media_ids = [media_item.id]
                additional_media = []
                previous_ids = json.loads(persistent_job.result_media_ids or "[]")
                for output_index, record in enumerate(output_records[1:], 1):
                    other = await session.get(MediaItem, previous_ids[output_index]) if output_index < len(previous_ids) else None
                    other_created = other is None
                    if other is None:
                        other_path = preserve_remote_output_suffix(
                            str(Path(output_path).with_name(Path(output_path).stem + f"_output_{output_index}" + Path(output_path).suffix)),
                            {"_output_asset_id": record.asset_id})
                        staged_sources.append(other_path)
                        await asyncio.to_thread(Path(other_path).write_bytes, record.data)
                        other = await self._insert_generated_file(other_path, session=session, chat_item_id=chat_item_id,
                                                                 generation_metadata=generation_metadata_json, ephemeral_run_id=ephemeral_run_id)
                    other.tool_id, other.preset_id = job.tool_id, job.preset_id
                    if not ephemeral_run_id:
                        other_storage = await stage_managed_media(session, media=other, profile_id=profile_id, remove_source=True)
                        if other_created:
                            staged_compat_paths.append(other.file_path)
                            if other_storage and other_storage.object_key:
                                staged_cas_keys.append(other_storage.object_key)
                        await self._record_lineage(other.id, lineage_data.get('source_inputs', []), task_type, session)
                        await propagate_tool_lineage(session, other.id, source_ids, job.tool_id)
                        if job.project_id:
                            from project_service import attach_media_to_project
                            await attach_media_to_project(session, job.project_id, other.id)
                    other_attached = await attach_sidecars(session, media=other, sidecars=record.sidecars, profile_id=profile_id)
                    for sc_row in other_attached or []:
                        if getattr(sc_row, "storage_object_id", None):
                            from database import StorageObject
                            sc_storage = await session.get(StorageObject, sc_row.storage_object_id)
                            if sc_storage and sc_storage.object_key:
                                staged_cas_keys.append(sc_storage.object_key)
                    asset_id = await finalize_generation_output(session, job=persistent_job, media=other,
                                                                 expires_at=auto_delete_at, output_index=output_index)
                    output_media_ids.append(other.id)
                    additional_media.append((other, asset_id))
                if not media_item.file_hash:
                    raise RuntimeError(f"media item {media_item.id} has no file hash")

                # Outputs and completion commit together, and only while the row is
                # still this execution attempt (a cancel may have won meanwhile).
                request = json.loads(persistent_job.parameters)
                if _uploaded_mask(request.get("mask")):
                    request.pop("mask")
                claimed = await session.execute(
                    update(GenerationJob)
                    .where(*_same_attempt(job))
                    .values(
                        status='completed',
                        completed_at=completed_at,
                        auto_delete_at=None,  # Legacy inert; Asset.expires_at is canonical
                        result_media_id=media_item.id,
                        result_media_ids=json.dumps(output_media_ids),
                        parameters=compact_job_parameters(request, metadata),
                    )
                    .execution_options(synchronize_session=False)
                )
                if not claimed.rowcount:
                    await session.rollback()
                    log.info(f"Job {job.id}: no longer processing; discarding its outputs")
                    await _cleanup_uncommitted()
                    return

                from agent_media_retention import transfer_job_inputs
                await transfer_job_inputs(session, job.id, output_media_ids)

                # ONE commit for all database operations
                await session.commit()
                committed = True
                if auto_delete_at is not None:
                    from utils.background_tasks import notify_asset_expiration_changed

                    notify_asset_expiration_changed()
                log.info(f"Job {job.id}: Committed all post-generation DB operations for media {media_item.id}")
        except BaseException:
            if not committed:
                await _cleanup_uncommitted()
            raise

        if not ephemeral_run_id and media_item.storage_object_id is not None:
            try:
                from storage_service import cleanup_staged_source
                async with self._get_db(profile_id).async_session_maker() as cleanup_session:
                    for saved_media in [media_item, *(m for m, _ in additional_media)]:
                        await cleanup_staged_source(cleanup_session, media_id=saved_media.id)
            except Exception as exc:
                # The indexed ManagedArtifact is intentionally retained for
                # startup reconciliation; the committed object is authoritative.
                log.warning(
                    f"Job {job.id}: deferred managed ingest-source cleanup: {type(exc).__name__}"
                )

        if not ephemeral_run_id:
            # Large images get their `screen` delivery variant built in the
            # background so the slideshow finds it on disk. Never blocks or
            # fails the save; a miss is generated on first view instead.
            from utils.image_variants import schedule_eager_screen_for_media
            schedule_eager_screen_for_media(
                self._get_db(profile_id),
                [media_item.id, *(m.id for m, _ in additional_media)],
            )

        log.debug(f"Job {job.id}: TIMING - total post-gen DB ops: {(_time.time() - _t0)*1000:.0f}ms")

        # Update the generation_grid chat item with the media_id
        _t0 = _time.time()
        # This allows the LLM to see generated media IDs in future conversation turns
        await self._update_grid_with_media_id(job.id, media_item.id, profile_id=profile_id)
        log.debug(f"Job {job.id}: TIMING - _update_grid_with_media_id: {(_time.time() - _t0)*1000:.0f}ms")

        if not media_item:
            log.error(f"Job {job.id}: No media item created")
            return

        # Verify media item has file_hash before broadcasting (use profile's database)
        _t0 = _time.time()
        media_ready = False
        async with self._get_db(profile_id).async_session_maker() as session:
            result = await session.execute(
                select(MediaItem).where(MediaItem.id == media_item.id)
            )
            verified_media = result.scalar_one_or_none()
            if verified_media and verified_media.file_hash and verified_media.deleted_at is None:
                media_ready = True
                log.debug(f"Job {job.id}: Verified media item {media_item.id} has file_hash: {verified_media.file_hash}")
            else:
                log.error(f"Job {job.id}: Media item {media_item.id} has no file_hash after metadata wait!")
        log.debug(f"Job {job.id}: TIMING - verify file_hash: {(_time.time() - _t0)*1000:.0f}ms")

        # Apply auto-markers if specified
        auto_marker_ids = params.get('auto_marker_ids')
        if media_ready and auto_marker_ids and not ephemeral_run_id:
            await self._apply_auto_markers(media_item.id, auto_marker_ids, profile_id)

        # Only broadcast if media is fully ready with hash
        _t0 = _time.time()
        if not ephemeral_run_id and (media_ready or job.batch_id):
            job_dict = await self.get_job(job.id, profile_id=profile_id)
            if job.batch_id and (not job_dict or job_dict.get("result_media_id") != media_item.id):
                # Permanent deletion won the race after commit. Retire the
                # processing card or complete it with the surviving output.
                if self._websocket_manager:
                    instance = {"generator_instance_id": job.generator_instance_id}
                    if job_dict and job_dict.get("result_media_id"):
                        await self._websocket_manager.broadcast("generation_job_completed", {
                            **instance, "job": job_dict,
                        })
                    else:
                        await self._websocket_manager.broadcast("generation_job_deleted", {
                            **instance, "job_id": job.id,
                        })
                await self._handle_batch_job_completion(job, media_item, profile_id)
                return
        if media_ready and not ephemeral_run_id:
            if self._websocket_manager:
                await self._websocket_manager.broadcast('generation_job_completed', {
                    'job': job_dict,
                    'generator_instance_id': job.generator_instance_id,
    
                })

                if job_dict.get('result_asset_id'):
                    became_version = (
                        job_dict.get('output_disposition') == 'revision'
                        and str(job_dict['result_asset_id']) == str(job_dict.get('output_context_id'))
                    )
                    await self._websocket_manager.broadcast(
                        'asset_current_revision_changed' if became_version else 'asset_created',
                        {'asset_id': job_dict['result_asset_id'], 'media_id': media_item.id},
                    )

                for other, asset_id in additional_media:
                    if asset_id:
                        await self._websocket_manager.broadcast('asset_created', {'asset_id': asset_id, 'media_id': other.id})
                    await self._websocket_manager.broadcast('media_added', {'media_id': other.id, 'file_path': other.file_path})

                # Also broadcast media_added event so browse view refreshes
                await self._websocket_manager.broadcast('media_added', {
                    'media_id': media_item.id,
                    'file_path': verified_media.file_path
                })

            log.info(f"Job {job.id} completed successfully and broadcast to clients")

            # Track completion telemetry. durationMs = submit->result
            # (includes queue wait), queueMs = queued-before-execution,
            # computeMs = pure provider compute.
            duration_ms = int((completed_at - job.created_at).total_seconds() * 1000) if job.created_at else 0
            queue_ms = (
                int((job.started_at - job.created_at).total_seconds() * 1000)
                if job.created_at and job.started_at else 0
            )
            compute_ms = (
                int((completed_at - job.started_at).total_seconds() * 1000)
                if job.started_at else duration_ms
            )
            from telemetry import get_telemetry_client
            from pipeline_telemetry import tool_job_props
            get_telemetry_client().track("tool_completed", {
                **tool_job_props(job),
                "durationMs": duration_ms,
                "queueMs": max(0, queue_ms),
                "computeMs": max(0, compute_ms),
            }, category="generation")

            # Handle batch processing if this job is part of a batch
            if job.batch_id and media_item:
                try:
                    await self._handle_batch_job_completion(
                        job=job,
                        media_item=media_item,
                        profile_id=profile_id
                    )
                except Exception as e:
                    log.error(f"Job {job.id}: batch handling failed: {e}", exc_info=True)

            # Kick off the post-processing chain when the job carries one.
            # Chain-step jobs run under CHAIN_INSTANCE_ID so a chain never
            # re-triggers itself.
            chain_started = False
            post_chain = params.get('post_processing_chain')
            if post_chain:
                from postprocessing.executor import CHAIN_INSTANCE_ID, start_chain_for_job
                if job.generator_instance_id != CHAIN_INSTANCE_ID:
                    try:
                        chain_run_id = await start_chain_for_job(
                            job=job,
                            base_media_id=media_item.id,
                            chain_steps=post_chain,
                            prompts=prompts,
                            profile_id=profile_id,
                            websocket_manager=self._websocket_manager,
                        )
                        chain_started = chain_run_id is not None
                    except Exception as e:
                        log.error(f"Job {job.id}: Failed to start post-processing chain: {e}", exc_info=True)

            # Chainless pipelines settle at job completion; chained ones
            # settle when the chain run finishes (postprocessing.executor).
            if not chain_started:
                from pipeline_telemetry import emit_pipeline_settled
                emit_pipeline_settled(job, "completed", completed_at=completed_at)

        else:
            log.error(f"Job {job.id}: Media not ready, did not broadcast to clients")
        log.debug(f"Job {job.id}: TIMING - broadcast: {(_time.time() - _t0)*1000:.0f}ms")
        log.debug(f"Job {job.id}: TIMING - TOTAL post-generation: {(_time.time() - _post_gen_start)*1000:.0f}ms")


def _same_attempt(job) -> tuple:
    """WHERE clauses matching ``job`` only while it is still the processing
    attempt that started at ``job.started_at``."""
    started = (GenerationJob.started_at.is_(None) if job.started_at is None
               else GenerationJob.started_at == job.started_at)
    return (GenerationJob.id == job.id, GenerationJob.status == 'processing', started)


# Global queue instance
_generation_queue: Optional[GenerationQueue] = None


def get_generation_queue() -> GenerationQueue:
    """Get or create the global generation queue instance."""
    global _generation_queue
    if _generation_queue is None:
        _generation_queue = GenerationQueue()
    return _generation_queue
