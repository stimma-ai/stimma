"""Agent-bound vision payload encoding and cache helpers."""

from __future__ import annotations

import hashlib
import os
import tempfile
from io import BytesIO
from pathlib import Path

from PIL import Image

import app_dirs


AGENT_IMAGE_JPEG_QUALITY = 85
AGENT_IMAGE_CACHE_VERSION = 1


def get_cache_dir() -> Path:
    """Return the active cache directory (delegates dynamically to app_dirs)."""
    return app_dirs.get_cache_dir()


def encode_agent_jpeg(img: Image.Image) -> bytes:
    """Encode pixels for model vision input using the app-wide lossy policy."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = BytesIO()
    img.save(
        buf,
        format="JPEG",
        quality=AGENT_IMAGE_JPEG_QUALITY,
        optimize=True,
    )
    return buf.getvalue()


def media_agent_jpeg_cache_path(
    *,
    media_id: int,
    file_hash: str,
    max_side: int,
) -> Path:
    """Return the persistent JPEG cache path for one immutable library Media."""
    key = hashlib.sha256(
        (
            f"{file_hash}:{media_id}:{max_side}:"
            f"q{AGENT_IMAGE_JPEG_QUALITY}:v{AGENT_IMAGE_CACHE_VERSION}"
        ).encode("utf-8")
    ).hexdigest()
    return get_cache_dir() / "agent-vision" / key[:2] / key[2:4] / f"{key}.jpg"


def ephemeral_agent_vision_dir() -> Path:
    """Directory for short-lived vision snapshots not tied to an immutable Media."""
    return get_cache_dir() / "agent-vision" / "ephemeral"


def is_ephemeral_vision_path(path_str: str | Path | None) -> bool:
    """Return True if ``path_str`` points inside a tracked ephemeral vision dir."""
    if not path_str:
        return False
    try:
        candidate = Path(path_str).resolve(strict=False)
    except OSError:
        return False
    try:
        candidate.relative_to(ephemeral_agent_vision_dir().resolve(strict=False))
        return True
    except ValueError:
        pass
    return ".agent-vision" in candidate.parts


def purge_ephemeral_vision_path(path_str: str | Path | None) -> bool:
    """Delete an ephemeral agent-vision snapshot if it lives in an ephemeral dir."""
    if not is_ephemeral_vision_path(path_str):
        return False
    assert path_str is not None
    p = Path(path_str)
    try:
        if p.is_file() or p.is_symlink():
            p.unlink()
            return True
    except OSError:
        pass
    return False


def write_agent_jpeg(
    img: Image.Image,
    destination: Path | None = None,
    *,
    ephemeral_dir: Path | None = None,
) -> Path:
    """Write a JPEG snapshot atomically, or return an existing cached result."""
    if destination is not None and destination.exists():
        return destination

    if destination is None:
        target_dir = ephemeral_dir if ephemeral_dir is not None else ephemeral_agent_vision_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            suffix=".jpg",
            dir=target_dir,
            delete=False,
        ) as handle:
            destination = Path(handle.name)
        destination.write_bytes(encode_agent_jpeg(img))
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        suffix=".jpg.tmp",
        dir=destination.parent,
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_bytes(encode_agent_jpeg(img))
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
