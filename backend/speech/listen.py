"""What is said in a file, and when.

Two ready-made models, each doing what it is good at: Parakeet (through onnx-asr) writes down the
words, and Fairforth Align puts each of them on the sound to within a frame of video or so. A voice
that was made from a text keeps that text; only its times are taken from the sound.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import gc
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from functools import partial
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from core.logging import get_logger
from model_lifetime import IdleModelHandle, idle_seconds

from . import files
from .recognizer import RATE, Heard, Recognizer
from .sound import QUIET, NoSound, looks

log = get_logger(__name__)

ENGINE = "parakeet-tdt-0.6b-v3+fairforth-align-20m-v2"
ENGINE_VERSION = "1"  # raise it when results change, and everything is listened to again

# How sure the recognizer has to be, over a stretch of sound, for its words to count. Speech in a
# language it knows comes out above this, speech in any other and stray noises below.
CLEAR = 0.72
FEW = 3  # words: less than this in an unclear stretch is a noise, not somebody speaking
# The two models time a word independently. Further apart than this, its time is not sure. After a
# pause the recognizer writes a word down well before it starts, never as much after.
LATER, EARLIER = 0.4, 0.2  # seconds the word may be placed after, and before, where it was heard
TEXT_SECONDS = 3600.0  # a voice longer than this is listened to like any other sound


@dataclass
class Word:
    """A word as written, the seconds it starts and ends at, how sure we are of the word (0 to 1), and
    whether its time is sure enough to cut or place something on."""

    text: str
    start: float
    end: float
    sure: float = 1.0
    time_sure: bool = True


@dataclass
class Speech:
    """``outcome``: "words", "none" (nobody speaks) or "unclear" (a voice, but not in a language that
    can be made out). ``words_from``: "sound", or "text" for a voice made from a text."""

    outcome: str
    words: list[Word] = field(default_factory=list)
    language: str | None = None
    words_from: str = "sound"

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


def _plain(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def spoken_text(prompt: str) -> str:
    """The words of a voice's text: directions to the voice stand in brackets and are not said."""
    return " ".join(re.sub(r"\[[^\]]*\]", " ", prompt).split())


def _match(words: Sequence[str], heard: Sequence[Heard]) -> dict[int, Heard]:
    """Which heard word is which written one, also where a name was misheard."""
    a, b = [_plain(w) for w in words], [_plain(h.text) for h in heard]
    pairs: dict[int, Heard] = {}
    for kind, i, i2, j, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if kind == "equal" or (kind == "replace" and i2 - i == j2 - j):
            pairs.update((i + k, heard[j + k]) for k in range(i2 - i))
    return pairs


class Listener:
    """Both models, loaded when first needed and let go of when nobody has used them for a while."""

    def __init__(self, *, threads: int = 2):
        self._threads = threads
        self._lock = threading.Lock()  # one file at a time: more would only make each slower
        self._models: tuple[Recognizer, Any] | None = None
        self._idle = IdleModelHandle("Speech", idle_seconds("STIMMA_SPEECH_IDLE_SECONDS", 300), self._unload)

    def _unload(self) -> None:
        self._models = None
        gc.collect()
        if sys.platform == "linux":
            # The C library holds on to most of what the models used (700 MB) until it is asked.
            with contextlib.suppress(OSError, AttributeError):
                ctypes.CDLL(None).malloc_trim(0)

    def _load(self) -> tuple[Recognizer, Any]:
        if self._models is None:
            from fairforth_align import Aligner

            log.info("Loading the speech models...")
            self._models = (Recognizer(files.recognizer(), threads=self._threads),
                            Aligner(str(files.aligner()), threads=self._threads))
            log.info("Speech models loaded")
        return self._models

    def __call__(self, path: Path, *, text: str | None = None) -> Speech:
        """What is said in the file. ``text`` is what its voice was made from, if it was."""
        with self._lock, self._idle.use():
            return self._listen(Path(path), text)

    def _listen(self, path: Path, text: str | None) -> Speech:
        words: list[Word] = []
        heard: list[Heard] = []
        unclear = 0
        whole: list[np.ndarray] = []
        seconds = 0.0
        try:
            for samples, begin, start, end in looks(path):
                if text:
                    whole.append(samples[int(round((start - begin) * RATE)):
                                         None if end == float("inf") else int(round((end - begin) * RATE))])
                    seconds += len(whole[-1]) / RATE
                    if seconds > TEXT_SECONDS:
                        text, whole = None, []
                if np.abs(samples).max(initial=0.0) < QUIET:
                    continue
                # Only now: a file without sound, or with nothing in it, needs no models.
                recognize, align = self._load()
                found = [w for w in recognize(samples) if start <= begin + w.start < end]
                if not found:
                    continue
                sure = float(np.exp(np.mean(np.log([max(w.sure, 1e-3) for w in found]))))
                if sure < CLEAR:
                    unclear += len(found) if len(found) >= FEW else 0
                    continue
                words += _timed(align, samples, [w.text for w in found], dict(enumerate(found)), begin)
                heard += [replace(w, start=begin + w.start) for w in found]
        except NoSound:
            return Speech("none")
        if text and whole:
            told = text.split()
            _, align = self._load()
            return Speech("words", _timed(align, np.concatenate(whole), told, _match(told, heard), 0.0), words_from="text")
        if words:
            return Speech("words", words)
        return Speech("unclear" if unclear else "none")


def _timed(align: Any, samples: np.ndarray, texts: list[str], heard: dict[int, Heard], begin: float) -> list[Word]:
    """The words where the sound has them. ``begin`` is the second the samples start at."""
    try:
        placed = align(samples, " ".join(texts), unit="word", sample_rate=RATE)
    except ValueError as exc:
        # Nothing in the words it can place (only numbers, say), or more of them than fit the sound.
        log.debug(f"Words could not be placed on the sound: {exc}")
        placed = None
    length = len(samples) / RATE
    out = []
    for i, text in enumerate(texts):
        h = heard.get(i)
        if placed is not None:
            start, end = placed[i].start, placed[i].end
            sure = h is not None and -EARLIER <= start - h.start <= LATER
        else:
            start = h.start if h else length * i / len(texts)
            following = heard.get(i + 1)
            end = max(start, following.start if following else min(length, start + 0.4))
            sure = False
        out.append(Word(text, round(begin + start, 3), round(begin + max(start, end), 3), round(h.sure, 2) if h else 0.0, sure))
    return out


# Listening on demand, off the event loop. A line of its own: a batch waits here, not in the threads
# the rest of the app answers with.
_now = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech")


async def listen_now(path: Path, *, text: str | None = None) -> Speech:
    return await asyncio.get_running_loop().run_in_executor(_now, partial(get_listener(), path, text=text))


_listener: Listener | None = None
_listener_lock = threading.Lock()


def get_listener() -> Listener:
    global _listener
    with _listener_lock:
        if _listener is None:
            _listener = Listener()
        return _listener
