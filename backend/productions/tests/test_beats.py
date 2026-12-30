import shutil
import subprocess
import wave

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


def drum_track(path, seconds=32, first=0.37):
    samples, _ = drums(108, seconds, first=first)
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", ""))
        wav.writeframes((samples * 24000).astype("<i2").tobytes())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
async def test_rendered_music_keeps_the_drum_on_the_cut_across_joins(tmp_path):
    from productions.beats import find_beats
    from productions.render import render_timeline
    from productions.runner import run_program

    track, out = tmp_path / "groove.wav", tmp_path / "cut.mp4"
    # A sustained intro longer than the overlap must not displace a drum
    # or play again in place of the last beats of each phrase.
    drum_track(track, first=2.25)
    rhythm = await find_beats(track)
    assert rhythm["bpm"] == pytest.approx(108, abs=1)
    assert rhythm["beats"][0] == pytest.approx(2.25, abs=0.04)
    slots = {"song": {"kind": "audio", "takes": [{"id": "m1", "media_id": 1, "duration": 32,
                                                    "rhythm": rhythm, "has_audio": True}]}}
    timeline = await run_program(program_source="""\
@production(width=96, height=54, fps=24)
def build(p):
    beats = p.beats("song", loop_beats=16)
    for n in range(1, 18):
        p.card(str(n), until=beats[16*n], color="#000000" if n % 2 else "#FFFFFF")
    p.card("end", until=155)
    p.music("music", "song", loop_beats=16)
""", slots=slots)
    await render_timeline(timeline, media_paths={1: track}, out_path=out)
    pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(out), "-vn", "-ac", "1",
                                   "-ar", str(RATE), "-f", "f32le", "-"])
    samples = np.frombuffer(pcm, dtype="<f4")
    assert len(samples) / RATE == pytest.approx(155, abs=0.05)
    cuts = next(t["items"] for t in timeline["tracks"] if t["id"] == "V1")[1:]
    assert len(cuts) == 17
    # Measure the actual decoded kick at each crossfade and either side of it.
    # A shifted, missing or doubled beat would move or suppress the peak.
    for cut in cuts:
        for beat in (-1, 0, 1):
            wanted = cut["start"] + beat * 60 / 108
            start = int((wanted - 0.2) * RATE)
            around = np.abs(samples[start:start + int(0.4 * RATE)])
            assert around.max() > 0.18
            assert (start + around.argmax()) / RATE == pytest.approx(wanted, abs=0.055)
