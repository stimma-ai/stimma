"""Frame-aware size planning for image jobs on fixed-size and envelope models.

A job carries the user's target size and whether input_images[0] is the frame
(the edit base) in the desktop-only ``_size_request`` parameter (see
sizing.SIZING_PARAM). Before the provider call the queue turns it into a native
request with the shared rules in sizing.py:

- Frame: plan from the source image. Trim a sliver and/or resize the input to
  the native size, or pad it onto the native canvas by extending its edge
  pixels and crop the output back to the content afterwards.
- No frame: request a native size and center-crop the output to the target.

The output is only ever cropped, never resampled. Prepared inputs are
attempt-owned files in the start-frame cache (start_frame_crops), so the same
cleanup and startup recovery apply to them.
"""
from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np
from PIL import Image, ImageOps, PngImagePlugin

import sizing
import start_frame_crops
from core.logging import get_logger

log = get_logger(__name__)


@dataclass
class SizePlan:
    request: Tuple[int, int]
    #: Crop of the output in request coordinates, or None to use it as-is.
    output_crop: Optional[Dict[str, int]]
    final: Tuple[int, int]
    #: Attempt-owned prepared frame, discarded by the caller when the attempt ends.
    prepared_path: Optional[Path] = None


def _valid_request(size_request: Any) -> Optional[Tuple[Tuple[int, int], bool]]:
    if not isinstance(size_request, dict):
        return None
    target = size_request.get("target")
    try:
        tw, th = int(target[0]), int(target[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if tw <= 0 or th <= 0:
        return None
    return (tw, th), bool(size_request.get("frame"))


def image_size(path: str) -> Optional[Tuple[int, int]]:
    """Displayed (orientation-corrected) size of an image file, or None."""
    return _source_size(path)


def _source_size(path: str) -> Optional[Tuple[int, int]]:
    try:
        with Image.open(path) as im:
            w, h = im.size
            orientation = im.getexif().get(0x0112)
    except (OSError, ValueError):
        return None
    return (h, w) if orientation in (5, 6, 7, 8) else (w, h)


def _edge_pad(image: Image.Image, canvas: Tuple[int, int], content: Dict[str, int]) -> Image.Image:
    """Place ``image`` (already content-sized) on a canvas, filling the rest by
    extending its edge pixels outward."""
    arr = np.asarray(image)
    left, top = content["x"], content["y"]
    right = canvas[0] - left - arr.shape[1]
    bottom = canvas[1] - top - arr.shape[0]
    pad = [(top, bottom), (left, right)] + [(0, 0)] * (arr.ndim - 2)
    return Image.fromarray(np.pad(arr, pad, mode="edge"), mode=image.mode)


def write_frame(source: str, plan: Dict[str, Any], path: Path) -> None:
    """Write the frame the model receives: trimmed and resized, or padded."""
    request = tuple(plan["request"])
    with Image.open(source) as original:
        img = ImageOps.exif_transpose(original)
        if img.mode not in ("RGB", "RGBA", "L", "LA"):
            img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
        if plan["mode"] == "trim":
            crop = plan.get("sourceCrop")
            if crop:
                img = img.crop((crop["x"], crop["y"], crop["x"] + crop["width"], crop["y"] + crop["height"]))
            if img.size != request:
                img = img.resize(request, Image.LANCZOS)
        else:
            content = plan["content"]
            if img.size != (content["width"], content["height"]):
                img = img.resize((content["width"], content["height"]), Image.LANCZOS)
            img = _edge_pad(img, request, content)
        with path.open("xb") as output:
            img.save(output, format="PNG")


async def _prepare_frame(source: str, plan: Dict[str, Any], path: Path) -> None:
    abandoned = threading.Event()

    def write():
        try:
            write_frame(source, plan, path)
        finally:
            # The executor thread can outlive worker shutdown and open the
            # file after the queue has already run its own cleanup.
            if abandoned.is_set():
                start_frame_crops.discard(path)

    try:
        await asyncio.to_thread(write)
    except asyncio.CancelledError:
        abandoned.set()
        raise


async def plan_job_size(schema: Optional[Dict[str, Any]], size_request: Any,
                        exec_params: Dict[str, Any], profile_id: str) -> Optional[SizePlan]:
    """Plan the native request for an image job and prepare its frame.

    Updates ``exec_params`` width/height (and input_images[0] when the frame is
    prepared). Returns None when the tool has neither a size list nor an
    envelope, or the request is unusable; the job then runs as sent.
    """
    parsed = _valid_request(size_request)
    props = (schema or {}).get("properties") or {}
    allowed = sizing.allowed_dimensions(props)
    envelope = sizing.envelope_from_schema(props)
    if parsed is None or not (allowed or envelope) or "width" not in exec_params:
        return None
    target, frame = parsed
    images = exec_params.get("input_images")
    source = images[0] if frame and isinstance(images, list) and images else None
    frame_size = None
    # A mask is drawn on the source's pixels; reshaping the frame would misalign it.
    if isinstance(source, str) and os.path.isfile(source) and not exec_params.get("mask"):
        frame_size = await asyncio.to_thread(_source_size, source)

    plan = sizing.plan_job(target, frame_size, allowed, envelope)
    request = (int(plan["request"][0]), int(plan["request"][1]))
    exec_params["width"], exec_params["height"] = request
    output_crop = plan.get("outputCrop") if "mode" in plan else plan.get("crop")
    result = SizePlan(request=request, output_crop=output_crop, final=sizing.plan_final_size(plan))

    if frame_size and "mode" in plan:
        unchanged = plan["mode"] == "trim" and not plan.get("sourceCrop") and frame_size == request
        if not unchanged:
            path = None
            try:
                path = start_frame_crops.new_crop_path(profile_id)
                await _prepare_frame(source, plan, path)
            except (OSError, ValueError) as exc:
                if path is not None:
                    start_frame_crops.discard(path)
                log.warning("frame preparation failed; sending the original", error=str(exc))
                # Without the prepared frame the edit runs as a plain request.
                plan = sizing.plan_job(target, None, allowed, envelope)
                request = (int(plan["request"][0]), int(plan["request"][1]))
                exec_params["width"], exec_params["height"] = request
                return SizePlan(request=request, output_crop=plan.get("crop"),
                                final=sizing.plan_final_size(plan))
            result.prepared_path = path
            exec_params["input_images"] = [str(path), *images[1:]]
    return result


def crop_output(path: str, plan: SizePlan) -> Optional[Tuple[int, int]]:
    """Crop a finished image to the plan's content, in place. The crop scales
    with the output when the provider returned a different size than asked.
    Returns the new size, or None when nothing changed."""
    crop = plan.output_crop
    if not crop:
        return None
    with Image.open(path) as original:
        fmt = original.format or "PNG"
        info = dict(original.info)
        exif = original.getexif()
        img = ImageOps.exif_transpose(original)
        ow, oh = img.size
        if (ow, oh) == plan.final:
            return None
        sx, sy = ow / plan.request[0], oh / plan.request[1]
        box = (
            round(crop["x"] * sx), round(crop["y"] * sy),
            round((crop["x"] + crop["width"]) * sx), round((crop["y"] + crop["height"]) * sy),
        )
        box = (max(0, box[0]), max(0, box[1]), min(ow, box[2]), min(oh, box[3]))
        cropped = img.crop(box)
        cropped.load()

    save_kwargs: Dict[str, Any] = {}
    if info.get("icc_profile"):
        save_kwargs["icc_profile"] = info["icc_profile"]
    if fmt == "PNG":
        text = PngImagePlugin.PngInfo()
        for key, value in info.items():
            if isinstance(value, str):
                text.add_text(key, value)
        save_kwargs["pnginfo"] = text
    else:
        if 0x0112 in exif:
            del exif[0x0112]
        if len(exif):
            save_kwargs["exif"] = exif.tobytes()
        if fmt in ("JPEG", "WEBP"):
            save_kwargs["quality"] = 95
    if fmt == "JPEG" and cropped.mode not in ("RGB", "L", "CMYK"):
        cropped = cropped.convert("RGB")

    tmp = Path(path).with_name(f".{Path(path).name}.crop")
    try:
        with tmp.open("wb") as output:
            cropped.save(output, format=fmt, **save_kwargs)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return cropped.size
