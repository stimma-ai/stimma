"""The recognizer: Parakeet TDT 0.6B v3, run by onnx-asr on the ONNX Runtime this server ships.

onnx-asr reads NVIDIA's own export, with the decoder and joiner in one file. The copy the desktop
app dictates with keeps them apart, so ``_Parakeet`` tells onnx-asr how to run that one. Everything
else, from the sound's features to the decoding, is the package's.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from onnx_asr.manager import Manager
from onnx_asr.models.nemo import NemoConformerRnnt, NemoConformerTdt
from onnx_asr.onnx import create_onnx_session
from onnx_asr.resolver import ModelSpec, Resolver

RATE = 16_000
_NEW = " "  # what a piece that starts a word begins with


@dataclass
class Heard:
    """A word as the recognizer wrote it, about when it starts, and how sure it is of the word."""

    text: str
    start: float
    sure: float


class _Parakeet(NemoConformerTdt):
    def __init__(self, model_files, preprocessor_factory, onnx_options):
        super(NemoConformerRnnt, self).__init__(model_files, preprocessor_factory, onnx_options)
        self._encoder = create_onnx_session(model_files["encoder"], onnx_options)
        self._decoder = create_onnx_session(model_files["decoder"], onnx_options)
        self._joiner = create_onnx_session(model_files["joiner"], onnx_options)
        self._predicted = None

    @property
    def _features_size(self) -> int:
        return 128

    def _create_state(self):
        self._predicted = None
        return np.zeros((2, 1, 640), dtype=np.float32), np.zeros((2, 1, 640), dtype=np.float32)

    def _decode(self, prev_tokens, prev_state, encoder_out):
        # What the decoder expects next only changes with a new token, not with every step of the sound.
        if self._predicted is None or self._predicted[0] != len(prev_tokens):
            names = [i.name for i in self._decoder.get_inputs()]
            out = self._decoder.run(None, dict(zip(names, (
                np.array([[prev_tokens[-1] if prev_tokens else self._blank_idx]], dtype=np.int32),
                np.array([1], dtype=np.int32), *prev_state))))
            self._predicted = len(prev_tokens), out[0], (out[2], out[3])
        _, predicted, state = self._predicted
        scores = self._joiner.run(None, {
            "encoder_outputs": encoder_out[None, :, None], "decoder_outputs": predicted})[0].reshape(-1)
        return scores[: self._vocab_size], int(scores[self._vocab_size:].argmax()), state


class Recognizer:
    def __init__(self, folder: Path, *, threads: int):
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.log_severity_level = 3
        options.enable_cpu_mem_arena = False  # memory goes back as soon as a stretch of sound is done
        # Threads that wait for work sleep instead of keeping a core busy.
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        spec = ModelSpec(_Parakeet, lambda _: {
            "encoder": "encoder.int8.onnx", "decoder": "decoder.int8.onnx", "joiner": "joiner.int8.onnx",
            "vocab": "tokens.txt"})
        manager = Manager({"sess_options": options, "providers": ["CPUExecutionProvider"]})
        self._model = manager.create_asr(Resolver(spec, local_dir=folder)).with_timestamps()

    def __call__(self, samples: np.ndarray) -> list[Heard]:
        found = self._model.recognize(samples, sample_rate=RATE)
        out: list[Heard] = []
        sure: list[list[float]] = []
        for piece, at, chance in zip(found.tokens or (), found.timestamps or (), found.logprobs or ()):
            if piece.startswith("<"):
                continue  # a mark of the model's own, not something said
            if (piece.startswith(_NEW) and any(c.isalnum() for c in piece)) or not out:
                out.append(Heard("", at, 0.0))
                sure.append([])
            out[-1].text += piece.strip()
            if any(c.isalnum() for c in piece):
                sure[-1].append(chance)
        for word, chances in zip(out, sure):
            word.sure = float(np.exp(np.mean(chances))) if chances else 0.0
        return [w for w in out if any(c.isalnum() for c in w.text)]
