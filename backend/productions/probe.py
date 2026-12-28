"""Media facts for a production take: kind, length, picture size, frame rate, sound.

The picture size is the display size: a clip with non-square pixels reports the width it is
shown at, so everything computed from it (and the render, which scales the crop to its box)
works on display pixels.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path

IMAGE_CODECS = {"png", "mjpeg", "jpegls", "webp", "gif", "bmp", "tiff", "jpeg2000", "jpegxl", "avif", "heif",
                "qoi", "pam", "ppm", "pgm", "pbm", "sgi", "targa", "dpx", "exr"}
IMAGE_FORMATS = ("image2", "png_pipe", "jpeg_pipe", "webp_pipe", "bmp_pipe", "tiff_pipe", "gif_pipe",
                 "jpegxl_pipe", "qoi_pipe", "pam_pipe", "ppm_pipe", "pgm_pipe", "pbm_pipe", "j2k_pipe")


class ProbeError(Exception):
    pass


def ffprobe_path() -> str | None:
    return shutil.which("ffprobe")


def _rate(value: str | None) -> float | None:
    if not value or value in ("0/0", "0"):
        return None
    try:
        if "/" in value:
            n, d = value.split("/", 1)
            return float(n) / float(d) if float(d) else None
        return float(value)
    except ValueError:
        return None


def _float(value) -> float | None:
    try:
        v = float(value)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _sar(value: str | None) -> float | None:
    if not value or ":" not in str(value):
        return None
    try:
        n, d = (float(x) for x in str(value).split(":", 1))
    except ValueError:
        return None
    return n / d if n > 0 and d > 0 else None


def _rotation(stream: dict) -> int:
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            try:
                return int(round(float(side["rotation"])))
            except (TypeError, ValueError):
                pass
    try:
        return int((stream.get("tags") or {}).get("rotate", 0))
    except (TypeError, ValueError):
        return 0


def facts_from_probe(info: dict) -> dict:
    """Interpret ffprobe JSON (-show_streams -show_format)."""
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = _float(fmt.get("duration"))
    if video is None and audio is None:
        raise ProbeError("no picture or sound in the file")
    if video is None:
        return {"kind": "audio", "duration": duration or _float(audio.get("duration")), "width": None,
                "height": None, "fps": None, "has_audio": True}
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    # Non-square pixels: report the size the picture is shown at.
    sar = _sar(video.get("sample_aspect_ratio"))
    if sar and abs(sar - 1.0) > 1e-3 and width:
        width = max(1, round(width * sar))
    if abs(_rotation(video)) % 180 == 90:
        width, height = height, width
    format_name = fmt.get("format_name") or ""
    frames = video.get("nb_frames")
    is_image = (video.get("codec_name") in IMAGE_CODECS and
                (any(f in format_name.split(",") for f in IMAGE_FORMATS) or frames in ("1", 1)))
    if video.get("codec_name") == "gif" and (frames not in ("1", 1)) and duration and duration > 0.1:
        is_image = False
    if is_image:
        return {"kind": "still", "duration": None, "width": width, "height": height, "fps": None,
                "has_audio": False}
    fps = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
    if fps is not None and not (0 < fps <= 1000):
        fps = None
    return {"kind": "clip", "duration": duration or _float(video.get("duration")), "width": width,
            "height": height, "fps": round(fps, 4) if fps else None, "has_audio": audio is not None}


async def probe_media(path: Path) -> dict:
    """{"kind": "clip"|"still"|"audio", "duration", "width", "height", "fps", "has_audio"}."""
    ffprobe = ffprobe_path()
    if not ffprobe:
        raise ProbeError("ffprobe is not installed")
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ProbeError("ffprobe timed out") from None
    if proc.returncode != 0:
        raise ProbeError((err or b"").decode("utf-8", "replace").strip()[-500:] or "ffprobe failed")
    try:
        info = json.loads(out.decode("utf-8", "replace"))
    except ValueError as e:
        raise ProbeError(f"unreadable ffprobe output: {e}") from e
    return facts_from_probe(info)


CUT_SCORE = 0.3
MIN_SHOT = 0.4
_PTS = re.compile(r"pts_time:([0-9.]+)")


async def find_cuts(path: Path, duration: float, *, timeout: float = 90.0) -> list[float]:
    """The times (seconds) where the picture changes from one shot to another in one frame."""
    from productions.render import ffmpeg_path

    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise ProbeError("ffmpeg is not installed")
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:v:0", "-an",
        "-vf", f"scale=320:-2,select='gt(scene,{CUT_SCORE})',metadata=print:file=-", "-f", "null", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            raise ProbeError("looking for cuts took too long") from None
        raise
    if proc.returncode != 0:
        raise ProbeError((err or b"").decode("utf-8", "replace").strip()[-500:] or "ffmpeg failed")
    cuts: list[float] = []
    for found in _PTS.findall(out.decode("utf-8", "replace")):
        t = float(found)
        if t - (cuts[-1] if cuts else 0.0) >= MIN_SHOT and duration - t >= MIN_SHOT:
            cuts.append(round(t, 4))
    return cuts


# -- sound --------------------------------------------------------------------------------

QUIET_DB = -45.0  # below this a stretch counts as silence
SILENT_LUFS = -55.0  # a whole sound this quiet is as good as none
_LUFS = re.compile(r"^\s*I:\s*(-?[0-9.]+|-inf|nan) LUFS", re.M)
_PEAK = re.compile(r"^\s*Peak:\s*(-?[0-9.]+|-inf|nan) dBFS", re.M)
_SILENCE = re.compile(r"silence_(start|end): (-?[0-9.]+)")
_sound_cache: dict[tuple[str, int, int], dict] = {}


def sound_from_log(log: str, duration: float | None) -> dict:
    """{"lufs", "peak", "from", "to"} from ffmpeg's ebur128 and silencedetect output; lufs is None for silence."""
    def last(pattern):
        found = pattern.findall(log)
        try:
            v = float(found[-1]) if found else None
        except ValueError:
            return None
        return v if v is not None and v == v and v != float("-inf") else None

    lufs, peak = last(_LUFS), last(_PEAK)
    end = duration or 0.0
    start = 0.0
    marks = [(kind, max(0.0, float(t))) for kind, t in _SILENCE.findall(log)]
    if marks and marks[0][0] == "start" and marks[0][1] <= 0.05:
        start = next((t for kind, t in marks if kind == "end"), end)
    if marks and marks[-1][0] == "start":
        end = marks[-1][1]
    elif marks and duration and marks[-1][1] >= duration - 0.05 and len(marks) > 1:
        end = marks[-2][1]
    if lufs is None or lufs <= SILENT_LUFS:
        return {"lufs": None, "peak": peak, "from": 0.0, "to": 0.0}
    return {"lufs": round(lufs, 1), "peak": peak, "from": round(start, 2), "to": round(max(start, end), 2)}


PEAKS_PER_SECOND = 60


async def sound_peaks(path: Path, *, timeout: float = 60.0) -> bytes:
    """The outline of a file's sound: PEAKS_PER_SECOND values a second, 0..255; empty when there is none."""
    import numpy as np
    from productions.render import ffmpeg_path

    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return b""
    per = 100
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0", "-vn", "-ac", "1",
        "-ar", str(PEAKS_PER_SECOND * per), "-f", "s16le", "-", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            return b""
        raise
    samples = np.abs(np.frombuffer(out[:len(out) - len(out) % 2], dtype="<i2").astype(np.int32))
    if proc.returncode != 0 or not len(samples):
        return b""
    samples = np.pad(samples, (0, -len(samples) % per))
    return np.minimum(255, samples.reshape(-1, per).max(axis=1) >> 7).astype(np.uint8).tobytes()


def loudest_second(peaks: bytes) -> float | None:
    """The middle of the second in which the most is heard, in seconds."""
    per = PEAKS_PER_SECOND
    if not peaks:
        return None
    if len(peaks) <= per:
        return round(len(peaks) / per / 2, 1)
    total = best = sum(peaks[:per])
    at = 0
    for i in range(per, len(peaks)):
        total += peaks[i] - peaks[i - per]
        if total > best:
            best, at = total, i - per + 1
    return round((at + per / 2) / per, 1)


def heard_ranges(peaks: bytes, *, gap: float = 0.35, before: float = 0.08, after: float = 0.15) -> list[tuple[float, float]]:
    """The stretches of a voice between its pauses, in seconds, each with a little air around it.

    A pause is at least ``gap`` seconds near the quietest the recording gets. The same rule as
    `heardRanges` in the editor.
    """
    if not peaks:
        return []
    per = PEAKS_PER_SECOND
    floor, top = sorted(peaks)[len(peaks) // 10], max(peaks)
    line = max(top * 0.08, floor * 2.0, 3)
    runs: list[list[int]] = []
    for i, v in enumerate(peaks):
        if v < line:
            continue
        if runs and i - runs[-1][1] <= gap * per:
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1])
    end = len(peaks) / per
    return [(max(0.0, a / per - before), min(end, b / per + after)) for a, b in runs if b - a >= 0.06 * per]


async def tighten(path: Path, out_path: Path, *, start: float = 0.0, end: float | None = None,
                  timeout: float = 120.0) -> tuple[float, float]:
    """Write a voice (or its part from ``start`` to ``end``) without its long pauses to a wav.

    Returns its length before and after; equal when there were none.
    """
    from productions.render import ffmpeg_path

    peaks = await sound_peaks(path)
    first = max(0, round(start * PEAKS_PER_SECOND))
    peaks = peaks[first:None if end is None else max(first, round(end * PEAKS_PER_SECOND))]
    offset = first / PEAKS_PER_SECOND
    ranges = [(a + offset, b + offset) for a, b in heard_ranges(peaks)]
    length = len(peaks) / PEAKS_PER_SECOND
    total = sum(b - a for a, b in ranges)
    if not ranges or length - total < 0.15:
        return length, length
    parts = [f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.02,"
             f"afade=t=out:st={max(0.0, b - a - 0.03):.3f}:d=0.03[p{i}]" for i, (a, b) in enumerate(ranges)]
    graph = ";".join(parts) + ";" + "".join(f"[p{i}]" for i in range(len(ranges))) + f"concat=n={len(ranges)}:v=0:a=1[out]"
    if len(ranges) == 1:
        graph = parts[0].replace("[p0]", "[out]")
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_path(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path), "-filter_complex", graph,
        "-map", "[out]", "-c:a", "pcm_s16le", str(out_path),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            raise ProbeError("taking out the pauses took too long") from None
        raise
    if proc.returncode != 0:
        raise ProbeError((err or b"").decode("utf-8", "replace").strip()[-500:] or "ffmpeg failed")
    return length, total


async def sound_facts(path: Path, duration: float | None = None, *, timeout: float = 60.0) -> dict | None:
    """How loud a file sounds and which part of it is heard; None when that can't be measured."""
    from productions.render import ffmpeg_path

    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return None
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key in _sound_cache:
        return _sound_cache[key]
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0", "-vn",
        "-af", f"silencedetect=n={QUIET_DB:g}dB:d=0.25,ebur128=peak=sample:framelog=quiet", "-f", "null", "-",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            return None
        raise
    if proc.returncode != 0:
        return None
    facts = sound_from_log((err or b"").decode("utf-8", "replace"), duration)
    if len(_sound_cache) > 2000:
        _sound_cache.clear()
    _sound_cache[key] = facts
    return facts
