"""Attempt-owned image-to-video inputs. Only the source id and shape are queued."""
import asyncio
import json
import re
import struct
import threading
import uuid

from PIL import Image, ImageOps
from sqlalchemy import String, cast, select

import app_dirs
from core.logging import get_logger
from database import GenerationJob, MediaItem, MediaLineage

log = get_logger(__name__)

_LEGACY = re.compile(r"frame_[1-9][0-9]*_[1-9][0-9]*x[1-9][0-9]*_[0-9]{13}\.png")
_ATTEMPT = re.compile(r"[0-9a-f]{32}\.png")


def cache_dir(profile_id):
    return app_dirs.get_cache_dir() / "profiles" / profile_id / "start-frame-crops"


def _private_dir(directory, root):
    return directory.is_relative_to(root) and directory.resolve() == root.resolve() / directory.relative_to(root)


def new_crop_path(profile_id):
    root = cache_dir(profile_id)
    if not _private_dir(root, app_dirs.get_cache_dir()):
        raise ValueError("Invalid start-frame cache directory")
    root.mkdir(parents=True, exist_ok=True)
    return root / f"{uuid.uuid4().hex}.png"


def center_crop(image, shape):
    w, h = image.size
    target = shape[0] / shape[1]
    if w / h > target:
        cw, ch = max(1, round(h * target)), h
    else:
        cw, ch = w, max(1, round(w / target))
    left, top = (w - cw) // 2, (h - ch) // 2
    return image.crop((left, top, left + cw, top + ch))


def write_crop(source, shape, path):
    with Image.open(source) as original:
        cropped = center_crop(ImageOps.exif_transpose(original), shape)
        with path.open("xb") as output:
            cropped.save(output, format="PNG")


async def prepare_crop(source, shape, path):
    abandoned = threading.Event()

    def write():
        try:
            write_crop(source, shape, path)
        finally:
            # The executor thread can outlive worker shutdown and open the
            # file after the queue has already run its own cleanup.
            if abandoned.is_set():
                discard(path)

    try:
        await asyncio.to_thread(write)
    except asyncio.CancelledError:
        abandoned.set()
        raise


def discard(path):
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("start-frame cleanup deferred", error_type=type(exc).__name__)


def _recognized(directory, root, pattern):
    if _private_dir(directory, root) and directory.is_dir():
        return [p for p in directory.iterdir()
                if pattern.fullmatch(p.name) and not p.is_symlink() and p.is_file()]
    return []


def _matches_legacy_png(path):
    # The old writer included the actual cropped raster dimensions in its name.
    # Check the PNG header without decoding potentially large staged images.
    try:
        with path.open("rb") as image:
            header = image.read(24)
        return (header.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                and len(header) == 24
                and "%dx%d" % struct.unpack(">II", header[16:]) == path.name.split("_")[2])
    except OSError:
        return False


async def recover_start_frame_crops(profiles, registry):
    """Before workers start, retire interrupted writes and unclaimed legacy crops."""
    candidates = []
    for profile in profiles:
        try:
            attempts = _recognized(cache_dir(profile.id), app_dirs.get_cache_dir(), _ATTEMPT)
            for path in attempts:
                discard(path)
            staging = app_dirs.get_managed_staging_dir(profile.id, "generated")
            candidates.extend(_recognized(staging, app_dirs.get_data_dir(), _LEGACY))
        except (OSError, RuntimeError) as exc:
            log.warning("start-frame scan deferred", error_type=type(exc).__name__)
    if not candidates:
        return

    # Protect even cross-profile references, portable locators and failed rows
    # eligible for retry. Matching by basename errs on the side of retention.
    protected = set()
    for profile in profiles:
        async with registry.get_database(profile.id).async_session_maker() as session:
            for column, predicate in (
                (GenerationJob.parameters, GenerationJob.status != "completed"),
                (cast(MediaItem.file_path, String), True),
                (cast(MediaLineage.source_file_path, String), MediaLineage.source_media_id.is_(None)),
            ):
                rows = await session.stream_scalars(select(column).where(predicate, column.contains("frame_")))
                async for value in rows:
                    protected.update(_LEGACY.findall(value))
            metadata = MediaItem.generation_metadata
            rows = await session.stream_scalars(select(metadata).where(metadata.contains("frame_")))
            async for value in rows:
                try:
                    record = json.loads(value)
                    for step in [record, *record.get("lineage_trace", [])]:
                        for source in step.get("source_inputs", []):
                            if not source.get("media_id"):
                                protected.update(_LEGACY.findall(source.get("file_path") or ""))
                except (ValueError, AttributeError, TypeError):
                    protected.update(_LEGACY.findall(value))
    for path in candidates:
        if path.name not in protected and _matches_legacy_png(path):
            discard(path)
