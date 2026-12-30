"""Import runtime-sensitive packages from a staged portable Python payload."""

from __future__ import annotations

import argparse
import importlib
from pathlib import Path
import sys


RUNTIME_IMPORTS = (
    "alembic",
    "cmap",
    "fairforth_align",
    "imgviz",
    "lxml",
    "numpy",
    "onnx",
    "onnx_asr",
    "onnxruntime",
    "osam",
    "PIL",
    "pypdfium2",
    "scipy",
    "skimage",
    "sqlalchemy",
    "tokenizers",
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("payload_dir", type=Path)
    args = parser.parse_args()
    payload = args.payload_dir.resolve()
    sys.path[:0] = [str(payload / "backend"), str(payload)]
    for module in RUNTIME_IMPORTS:
        importlib.import_module(module)
    print(f"Portable runtime import smoke passed ({len(RUNTIME_IMPORTS)} packages).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
