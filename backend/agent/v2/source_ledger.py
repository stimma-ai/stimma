"""The record, kept in a chat's workspace, of what each file there was made from.

Standard library only, and usable from any process: the backend records files
its own code writes, and ``shims/ffmpeg`` runs this module as a script for every
ffmpeg a shell command starts:

    python -I -S source_ledger.py <workspace> <ffmpeg> arg...

That runs ffmpeg unchanged and records each file it wrote with the content
hashes of the files it read, taken before the command goes on to move, replace
or delete them. ``file_sources`` resolves those hashes to library media.
"""
from __future__ import annotations

import contextlib
import glob as _glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Iterable, Sequence

LEDGER_NAME = ".stimma-sources.json"
# Image sequences (frames/%04d.png) can be large; past this many files the
# sequence is not traced rather than stalling the call.
_SEQUENCE_CAP = 5000
_LIST_FILE_MAX_BYTES = 1_000_000
# A loop cutting clips from one long video reads it once per clip. The hash of
# an input this large is kept in the ledger, so only the first run computes it.
_REMEMBERED_BYTES = 100_000_000

# (path, size, mtime_ns) -> sha256, so repeated calls over the same clips hash once.
_digest_cache: dict[tuple[str, int, int], str] = {}


def file_digest(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    key = (str(path), st.st_size, st.st_mtime_ns)
    cached = _digest_cache.get(key)
    if cached:
        return cached
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    digest = h.hexdigest()
    if len(_digest_cache) > 20000:
        _digest_cache.clear()
    _digest_cache[key] = digest
    return digest


def _ledger_path(workspace_dir: Path | str) -> Path:
    return Path(workspace_dir) / LEDGER_NAME


def read_ledger(workspace_dir: Path | str) -> dict[str, Any]:
    try:
        data = json.loads(_ledger_path(workspace_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("files"), dict) else {"version": 1, "files": {}}
    except (OSError, ValueError):
        return {"version": 1, "files": {}}


_ledger_lock = threading.Lock()


@contextlib.contextmanager
def _shared_with_processes(workspace_dir: Path | str):
    if sys.platform == "win32":  # Shell commands record nothing there.
        yield
        return
    import fcntl
    folder = os.open(workspace_dir, os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        yield
    finally:
        os.close(folder)


def write_ledger(workspace_dir: Path | str, entries: dict[str, dict[str, Any]],
                 digests: dict[str, list[Any]] | None = None) -> None:
    """Merge entries into the ledger. Agent code saves from its own thread, the
    app loop records ffmpeg runs, and shell commands record theirs from their
    own processes, hence the locks. Raises OSError when it can't be written."""
    with _ledger_lock, _shared_with_processes(workspace_dir):
        ledger = read_ledger(workspace_dir)
        ledger["files"].update(entries)
        if digests:
            ledger["digests"] = {**ledger.get("digests", {}), **digests}
        temp = _ledger_path(workspace_dir).with_suffix(".tmp")
        temp.write_text(json.dumps(ledger), encoding="utf-8")
        os.replace(temp, _ledger_path(workspace_dir))


# --- ffmpeg argv --------------------------------------------------------------

_SEQUENCE = re.compile(r"%0?\d*d")


def _expand(token: str, cwd: Path) -> list[Path]:
    """A path token as files: a plain path, or an image sequence pattern."""
    path = Path(token)
    if not path.is_absolute():
        path = cwd / path
    if _SEQUENCE.search(token):
        pattern = _SEQUENCE.sub("*", str(path).replace("[", "[[]"))
        matches = sorted(_glob.glob(pattern))
        return [Path(m) for m in matches[:_SEQUENCE_CAP]] if len(matches) <= _SEQUENCE_CAP else []
    return [path]


def _concat_list_entries(path: Path) -> list[Path] | None:
    """Files named by an ffmpeg concat list (``file 'clip.mp4'`` lines), or None."""
    try:
        if not path.is_file() or path.stat().st_size > _LIST_FILE_MAX_BYTES:
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    entries: list[Path] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("file "):
            continue
        name = line[5:].strip()
        if len(name) >= 2 and name[0] == name[-1] and name[0] in "'\"":
            name = name[1:-1].replace("'\\''", "'")
        entry = Path(name)
        entries.append(entry if entry.is_absolute() else path.parent / entry)
    return entries or None


def ffmpeg_inputs(argv: Sequence[str], cwd: Path) -> list[Path]:
    """Every file an ffmpeg command reads as media input, in order."""
    files: list[Path] = []
    for i, token in enumerate(argv[:-1]):
        if token != "-i":
            continue
        value = argv[i + 1]
        if value.startswith("concat:"):
            for part in value[len("concat:"):].split("|"):
                files.extend(_expand(part, cwd))
            continue
        if "://" in value or value.startswith(("pipe:", "-")):
            continue
        for path in _expand(value, cwd):
            listed = _concat_list_entries(path) if path.suffix.lower() in (".txt", ".ffconcat", ".list", "") else None
            files.extend(listed if listed is not None else [path])
    return files


def _snapshot(paths: Iterable[Path]) -> dict[Path, tuple[int, int] | None]:
    shot: dict[Path, tuple[int, int] | None] = {}
    for p in paths:
        try:
            st = p.stat()
            shot[p] = (st.st_size, st.st_mtime_ns) if p.is_file() else None
        except OSError:
            shot[p] = None
    return shot


class FfmpegTrace:
    """Before/after view of one ffmpeg run: what it read, what it wrote."""

    def __init__(self, argv: Sequence[str], cwd: Path):
        self.cwd = cwd
        self.inputs = ffmpeg_inputs(argv, cwd)
        input_tokens = {argv[i + 1] for i, t in enumerate(argv[:-1]) if t == "-i"}
        # Output candidates: bare (non-flag) tokens that aren't inputs. Option
        # values that aren't files simply never exist; files that only exist
        # before and after unchanged weren't written.
        self._candidates = [
            t for t in argv
            if t and not t.startswith("-") and t not in input_tokens
            and "=" not in t
        ]
        self._before = _snapshot(p for t in self._candidates for p in _expand(t, cwd))

    def outputs(self) -> list[Path]:
        after_paths = [p for t in self._candidates for p in _expand(t, self.cwd)]
        after = _snapshot(after_paths)
        inputs = {p.resolve() for p in self.inputs}
        return [p for p, state in after.items()
                if state is not None and state != self._before.get(p) and p.resolve() not in inputs]


def _run(argv: Sequence[str]) -> int:
    """Run a program as if it had been started directly: same input, output and
    open files, signals passed on, and its own way of ending."""
    child = subprocess.Popen(argv, close_fds=False)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, lambda number, _frame: child.send_signal(number))
    code = child.wait()
    return 128 - code if code < 0 else code


def _input_digests(workspace: str, paths: Iterable[Path]) -> tuple[list[str], dict[str, list[Any]]]:
    """Content hashes of these files, and what to remember of the large ones:
    path -> [file identity, hash], good until the file is changed or replaced."""
    known = read_ledger(workspace).get("digests", {})
    found: dict[str, None] = {}
    remember: dict[str, list[Any]] = {}
    for path in dict.fromkeys(p.resolve() for p in paths):
        if not path.is_file():
            continue
        st = path.stat()
        identity = [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        remembered, digest = known.get(str(path)) or (None, None)
        if remembered != identity:
            digest = file_digest(path)
            if digest and st.st_size >= _REMEMBERED_BYTES:
                remember[str(path)] = [identity, digest]
        if digest:
            found[digest] = None
    return list(found), remember


def main(workspace: str, ffmpeg: str, *argv: str) -> int:
    trace, inputs, remember = None, [], {}
    try:
        trace = FfmpegTrace(argv, Path.cwd())
        inputs, remember = _input_digests(workspace, trace.inputs)
    except Exception:  # Lineage is a record, never a reason to fail the call.
        pass
    code = _run([ffmpeg, *argv])
    if code == 0 and inputs:
        try:
            outputs = [d for d in map(file_digest, trace.outputs()) if d]
            write_ledger(workspace, {
                d: {"sources": keys} for d in outputs if (keys := [k for k in inputs if k != d])}, remember)
        except Exception:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
