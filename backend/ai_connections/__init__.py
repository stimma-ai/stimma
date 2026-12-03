"""Plan connections: Claude (Claude Code), ChatGPT (OpenAI's app sign-in) and Antigravity (agy).

See ``base.py`` for the shared contract and HTTP shape.
"""
from __future__ import annotations

import importlib

from .base import KINDS, Kind, Provider


def get_provider(kind: Kind) -> Provider:
    if kind not in KINDS:
        raise KeyError(kind)
    return importlib.import_module(f"{__name__}.{kind}").provider
