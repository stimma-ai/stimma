"""The sound of a file as the recognizer wants it, a look at a time, however long the file is."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator

import numpy as np

from .recognizer import RATE

LOOK = 28.0  # seconds taken at once, at most
LEAST = 18.0  # and at least, when a pause to end on comes this early
AROUND = 1.6  # seconds heard before and after a look, so no word is cut in two
QUIET = 1e-3  # a look whose loudest sample stays below this (-60 dB) is silence


class NoSound(Exception):
    """The file has no sound in it."""


class Unreadable(RuntimeError):
    """The file's sound could not be read."""


def _tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise Unreadable(f"FFmpeg is not installed on this system. Missing: {name}")
    return found


def has_sound(path: Path) -> bool:
    out = subprocess.run(
        [_tool("ffprobe"), "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "json", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if out.returncode != 0:
        raise Unreadable(out.stderr.decode("utf-8", "replace").strip()[-400:] or "The file could not be read")
    return bool(json.loads(out.stdout or b"{}").get("streams"))


def _pause(samples: np.ndarray) -> int:
    """Where it is quietest between LEAST and the end."""
    first, size = int(LEAST * RATE), int(0.02 * RATE)
    level = np.abs(samples[first:]).astype(np.float64)
    level = level[: len(level) // size * size].reshape(-1, size).mean(axis=1)
    level = np.convolve(level, np.ones(9) / 9, mode="valid")
    return first + (int(level.argmin()) + 4) * size + size // 2


def looks(path: Path) -> Iterator[tuple[np.ndarray, float, float, float]]:
    """(samples, second they begin at, from, to): the words between `from` and `to` are this look's.

    Seconds count from the start of the file, also when its sound starts later than its picture."""
    if not has_sound(path):
        raise NoSound(str(path))
    around, most = int(AROUND * RATE), int(LOOK * RATE)
    said = tempfile.TemporaryFile()  # not a pipe: a broken file can fill one
    proc = subprocess.Popen(
        [_tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0", "-vn",
         "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=said)
    try:
        held = np.zeros(0, dtype=np.float32)  # from `begin` on
        begin, at, ended = 0, 0, False  # samples: what is held begins here; this look begins there
        while True:
            want = at - begin + most + around
            while len(held) < want and not ended:
                raw = proc.stdout.read((want - len(held)) * 2)
                if not raw:
                    ended = True
                    break
                held = np.concatenate([held, np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0])
            rest = held[at - begin:]
            if not len(rest):
                break
            last = ended and len(rest) <= most
            size = len(rest) if last else _pause(rest[:most])
            samples = held[: at - begin + size + around]
            yield samples, begin / RATE, at / RATE, float("inf") if last else (at + size) / RATE
            if last:
                break
            at += size
            keep = max(0, at - around)
            held, begin = held[keep - begin:], keep
        if ended and proc.wait(timeout=30) != 0:
            said.seek(0)
            raise Unreadable(said.read(65536).decode("utf-8", "replace").strip()[-400:] or "The sound could not be read")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        proc.wait()
        said.close()
