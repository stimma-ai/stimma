"""The two models' files.

The recognizer's are the ones the desktop app dictates with. Both keep one copy in
``<cache>/voice-models/``, with the layout and exact files the desktop expects, so whichever
needs them first downloads them for both.

Upstream revisions are pinned: later ones hold other exports, which the desktop app refuses.
"""

from __future__ import annotations

from pathlib import Path

import app_dirs
import model_cache
from privacy_lockdown import raise_if_enabled

_PARAKEET = "parakeet-tdt-0.6b-v3-int8"
RECOGNIZER = {"files": [
    {"path": "encoder.int8.onnx", "size": 652184281,
     "sha256": "acfc2b4456377e15d04f0243af540b7fe7c992f8d898d751cf134c3a55fd2247"},
    {"path": "decoder.int8.onnx", "size": 11845275,
     "sha256": "179e50c43d1a9de79c8a24149a2f9bac6eb5981823f2a2ed88d655b24248db4e"},
    {"path": "joiner.int8.onnx", "size": 6355277,
     "sha256": "3164c13fc2821009440d20fcb5fdc78bff28b4db2f8d0f0b329101719c0948b3"},
    {"path": "tokens.txt", "size": 93939,
     "sha256": "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d"},
]}
ALIGNER = {"files": [
    {"path": "onnx/model_int8.onnx", "size": 26984917,
     "sha256": "cb53d22afca46822140a58bf746802452ed6bb3eeb8ba21d529cf1399afb47bc"},
    {"path": "vocab.json", "size": 134444,
     "sha256": "13692bf30ce4491ff583b72b469a4ee7f6196d5c286136f7f7024dbbd9e44b7c"},
    {"path": "config.json", "size": 1993,
     "sha256": "50f43437da0327601636cb9a4bfe7a9dab7bf0639018f2145a1e797fcefdd20a"},
]}


def _ensure(prefix: str, manifest: dict, folder: Path, upstream: str) -> Path:
    if not model_cache.bundle_is_present(prefix, manifest, directory=folder) and not all(
            (folder / f["path"]).is_file() for f in manifest["files"]):
        raise_if_enabled("The speech model download is")  # from anybody's host, not only Stimma's
    return model_cache.ensure_bundle(prefix, manifest, directory=folder, mirrors=[upstream])


def recognizer() -> Path:
    """The recognizer's folder, downloading what is missing. Blocking."""
    return _ensure(
        f"parakeet/{_PARAKEET}", RECOGNIZER, app_dirs.get_cache_dir() / "voice-models" / _PARAKEET,
        "https://huggingface.co/csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/resolve/"
        "2bda32ec70b097a55adaa07d9a7173915b43cc78")


def aligner() -> Path:
    """The aligner's folder, downloading what is missing. Blocking."""
    prefix = "speech/fairforth-align-20m-v2"
    return _ensure(prefix, ALIGNER, model_cache.bundle_path(prefix),
                   "https://huggingface.co/Fairforth/align-20m-v2/resolve/ce98074a4261bc8d1c5528a7ae39b08bd689788c")
