"""Where the beats of a piece of music are, so that cuts can land on them."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from pathlib import Path

RATE = 22050
HOP = 256  # one step of the onset curve: 11.6 ms
WINDOW = 1024
BANDS = 32
SLOWEST, FASTEST = 60.0, 200.0
STEADY = 0.18  # below this the onsets do not come back regularly enough to speak of a beat
LEAST_SECONDS = 5.0
MOST_SECONDS = 900.0

_cache: OrderedDict[tuple[str, int, int], dict | None] = OrderedDict()


def onset_curve(samples):
    """How much new sound starts in each step, over all pitches."""
    import numpy as np

    count = 1 + (len(samples) - WINDOW) // HOP
    window = np.hanning(WINDOW).astype(np.float32)
    # Narrow bands low down, where the drums are, wider ones above.
    edges = np.unique(np.round(np.geomspace(2, WINDOW // 2, BANDS + 1)).astype(int))
    levels = np.empty((count, len(edges) - 1), dtype=np.float32)
    for at in range(0, count, 4096):
        steps = np.arange(at, min(at + 4096, count))
        frames = samples[steps[:, None] * HOP + np.arange(WINDOW)[None, :]] * window
        power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
        levels[steps] = np.add.reduceat(power, edges[:-1], axis=1)
    levels = np.log1p(levels * 100.0 / max(float(levels.mean()), 1e-12))
    rise = np.maximum(0.0, levels[2:] - levels[:-2])
    # The low drum counts most: it tells a beat from what is played between two.
    rise = rise.mean(axis=1) + 1.5 * rise[:, :max(2, rise.shape[1] // 4)].mean(axis=1)
    rise = np.concatenate([[0.0, 0.0], rise])
    # Against the loudness around it: about a second and a half.
    around = np.convolve(rise, np.ones(129) / 129, mode="same")
    curve = np.maximum(0.0, rise - around)
    spread = curve.std()
    return curve / spread if spread > 0 else curve


def beats_of(samples) -> dict | None:
    """{"bpm", "beats"} of mono samples at RATE; None when it has no steady beat."""
    import numpy as np

    if len(samples) < LEAST_SECONDS * RATE or not np.any(samples):
        return None
    curve = onset_curve(np.asarray(samples, dtype=np.float32))
    n = len(curve)
    per_minute = 60.0 * RATE / HOP
    size = 1 << (2 * n - 1).bit_length()
    spectrum = np.fft.rfft(curve - curve.mean(), size)
    again = np.fft.irfft(np.abs(spectrum) ** 2, size)[:n]
    if again[0] <= 0:
        return None
    again = again / again[0]
    lags = np.arange(int(per_minute / FASTEST), min(int(per_minute / SLOWEST) + 1, n // 4))
    if not len(lags):
        return None

    def at(lag):
        return np.interp(lag, np.arange(n), again)

    # A beat also comes back after two and four of them; people tap nearest to 120 a minute.
    both = np.sqrt(np.maximum(at(lags), 0.0) * np.maximum(at(2 * lags), 0.0))
    score = (0.9 * at(lags) + 2.0 * both + 0.5 * at(4 * lags)) * np.exp(-0.5 * (np.log2(per_minute / lags / 120.0) / 0.7) ** 2)
    lag = int(lags[int(np.argmax(score))])
    if max(at(lag), at(2 * lag)) < STEADY:
        return None
    # Closer than a step: from where it comes back after eight beats.
    many = next((m for m in (8, 4, 2) if m * lag + m < n // 2), 1)
    near = np.arange(many * lag - many, many * lag + many + 1)
    period = float(near[int(np.argmax(again[near]))]) / many
    # The path through the strongest onsets that keeps to the period.
    smooth = np.convolve(curve, np.exp(-0.5 * (np.arange(-3, 4) / 1.5) ** 2), mode="same")
    back = np.arange(int(round(period / 2)), int(round(period * 2)) + 1)
    cost = -500.0 * np.log(back / period) ** 2
    total, before = smooth.copy(), np.full(n, -1)
    for i in range(int(back[0]), n):
        reach = back[back <= i]
        ways = total[i - reach] + cost[: len(reach)]
        best = int(np.argmax(ways))
        if ways[best] > 0:
            total[i] += ways[best]
            before[i] = i - reach[best]
    tail = int(n - np.ceil(period))
    i = tail + int(np.argmax(total[tail:]))
    path = []
    while i >= 0:
        path.append(i)
        i = before[i]
    path = np.array(path[::-1])
    # Not into the silence before the music and after it.
    strong = smooth[path]
    keep = np.nonzero(strong > 0.25 * np.sqrt(np.mean(strong ** 2)))[0]
    if len(keep) < 8:
        return None
    path = path[keep[0]:keep[-1] + 1]
    # An onset shows once half a window has passed it.
    times = (path * HOP + WINDOW / 2) / RATE
    bpm = 60.0 / float(np.median(np.diff(times))) if period <= 0 else per_minute / period
    return {"bpm": round(bpm, 1), "beats": [round(float(t), 3) for t in times]}


async def find_beats(path: Path, *, timeout: float = 60.0) -> dict | None:
    """The beats of a file's sound, or None when it has no steady beat."""
    import numpy as np

    from productions.render import ffmpeg_path

    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key in _cache:
        return _cache[key]
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return None
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0", "-vn", "-ac", "1",
        "-ar", str(RATE), "-t", str(MOST_SECONDS), "-f", "s16le", "-", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            return None
        raise
    if proc.returncode != 0:
        return None
    samples = np.frombuffer(out[:len(out) - len(out) % 2], dtype="<i2").astype(np.float32) / 32768.0
    found = await asyncio.to_thread(beats_of, samples)
    _cache[key] = found
    while len(_cache) > 500:
        _cache.popitem(last=False)
    return found
