import numpy as np
import pytest

from productions.beats import RATE, beats_of


def drums(bpm: float, seconds: float = 20.0, first: float = 0.37, noise: float = 0.02):
    """Kick on every beat, a hat between, over a quiet chord."""
    rng = np.random.default_rng(1)
    t = np.arange(int(seconds * RATE)) / RATE
    out = 0.08 * np.sin(2 * np.pi * 220 * t) + noise * rng.standard_normal(len(t))
    at, n = first, 0
    want = []
    while at < seconds - 0.2:
        i = int(at * RATE)
        m = min(len(t) - i, RATE // 6)
        d = np.arange(m) / RATE
        if n % 2 == 0:
            out[i:i + m] += 0.9 * np.sin(2 * np.pi * 60 * d) * np.exp(-d * 25)
            want.append(at)
        else:
            out[i:i + m] += 0.12 * rng.standard_normal(m) * np.exp(-d * 60)
        at, n = at + 30.0 / bpm, n + 1
    return out.astype(np.float32), np.array(want)


@pytest.mark.parametrize("bpm", [84, 100, 120, 128, 150])
def test_beats_land_on_the_drum(bpm):
    samples, want = drums(bpm)
    found = beats_of(samples)
    assert found["bpm"] == pytest.approx(bpm, rel=0.01)
    beats = np.array(found["beats"])
    off = np.abs(beats[:, None] - want[None, :]).min(axis=1)
    assert np.median(off) < 0.02 and off.max() < 0.04
    assert len(beats) >= len(want) - 2


def test_no_beat_in_speech_like_noise_or_silence():
    rng = np.random.default_rng(3)
    assert beats_of(np.zeros(RATE * 10, dtype=np.float32)) is None
    # Bursts at no regular distance.
    out = 0.001 * rng.standard_normal(RATE * 20)
    at = 0.2
    while at < 19:
        i = int(at * RATE)
        out[i:i + 3000] += 0.5 * rng.standard_normal(3000) * np.exp(-np.arange(3000) / 900)
        at += rng.uniform(0.15, 0.9)
    assert beats_of(out.astype(np.float32)) is None
    assert beats_of(drums(120, seconds=3)[0]) is None
