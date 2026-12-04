"""For tests: proof that this process never opens, lists or changes anything in a folder.

``untouched(folder)`` is a context manager that records every file open and
folder listing this Python process makes under ``folder`` (through the audit
hooks Python raises for them) and snapshots the folder's files before and
after. ``seen`` lists what was opened or listed; ``changed`` says whether any
file was added, removed or rewritten.
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_WATCHES: list["Watch"] = []
_EVENTS = {"open", "os.listdir", "os.scandir", "os.remove", "os.rename", "os.mkdir", "shutil.rmtree"}


def _hook(event: str, args: tuple) -> None:
    if not _WATCHES or event not in _EVENTS or not args:
        return
    target = args[0]
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    try:
        path = os.path.realpath(os.fsdecode(target))
    except (TypeError, ValueError):
        return
    for watch in _WATCHES:
        if path == watch.root or path.startswith(watch.root + os.sep):
            watch.seen.append(f"{event} {path}")


_installed = False


def _install() -> None:
    global _installed
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True


def snapshot(folder: Path) -> dict[str, bytes]:
    if not folder.exists():
        return {}
    return {str(p.relative_to(folder)): (p.read_bytes() if p.is_file() else b"<dir>")
            for p in sorted(folder.rglob("*"))}


class Watch:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.root = os.path.realpath(folder)
        self.seen: list[str] = []
        self.before: dict[str, bytes] = {}
        self.after: dict[str, bytes] = {}

    @property
    def changed(self) -> bool:
        return self.before != self.after


@contextmanager
def untouched(folder: Path) -> Iterator[Watch]:
    _install()
    watch = Watch(folder)
    watch.before = snapshot(folder)
    _WATCHES.append(watch)
    try:
        yield watch
    finally:
        _WATCHES.remove(watch)
        watch.after = snapshot(folder)
