"""The record, kept in a chat's workspace, of what each file there was made from.

Standard library only, and usable from any process: the backend records files
its own code writes, and every media program a shell command starts runs through
this module as a script (``command_tracing`` puts it in their place):

    python -I -S source_ledger.py <program> arg...

That runs the program unchanged and records each file it wrote with the content
hashes of the files it read, taken before the command goes on to move, replace
or delete them. ``file_sources`` resolves those hashes to library media.

An entry is ``{"sources": [...]}``, empty for a file known to be made from
nothing. ``imported`` marks a download, ``base`` the source a file is a changed
version of, ``item`` the library item a file was last saved as, ``items`` the
one each path with these bytes was saved as, and
``incomplete`` sources that aren't all of them. A file with no entry is one
nothing is known about.

The ledger is a file of lines, one added per write, so a run that saves
thousands of frames stays quick.
"""
from __future__ import annotations

import contextlib
import glob as _glob
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Iterable, Sequence

LEDGER_NAME = ".stimma-sources.jsonl"
# Everything in one JSON object: how it was kept before. Still read.
_EARLIER_NAME = ".stimma-sources.json"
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


def _shared_folder(workspace_dir: Path | str) -> Path | None:
    """The project folder a chat shares with the project's other chats. Files
    move between them there, so what is known about files is kept there too."""
    path = Path(workspace_dir).resolve()  # .../projects/<id>/chats/<id>/workspace
    if len(path.parts) < 5 or path.parts[-3] != "chats" or path.parts[-5] != "projects":
        return None
    shared = path.parents[2] / "workspace"
    return shared if shared.is_dir() else None


def _read(folder: Path | str) -> dict[str, Any]:
    ledger: dict[str, Any] = {"files": {}, "digests": {}, "pipes": {}}
    with contextlib.suppress(OSError, ValueError):
        earlier = json.loads((Path(folder) / _EARLIER_NAME).read_text(encoding="utf-8"))
        if isinstance(earlier, dict) and isinstance(earlier.get("files"), dict):
            ledger["files"] = earlier["files"]
    try:
        lines = (Path(folder) / LEDGER_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ledger
    files = ledger["files"]
    for line in lines:
        try:
            added = json.loads(line)
        except ValueError:  # Cut short, by a full disk or a stopped computer.
            continue
        for digest, entry in added.get("files", {}).items():
            files[digest] = _merged(files.get(digest), entry)
        for digest, entry in added.get("unless_known", {}).items():
            files.setdefault(digest, entry)
        for part in ("digests", "pipes"):
            ledger[part].update(added.get(part, {}))
    return ledger


def read_ledger(workspace_dir: Path | str) -> dict[str, Any]:
    ledger = _read(workspace_dir)
    shared = _shared_folder(workspace_dir)
    if shared is not None:
        files = _read(shared)["files"]
        for digest, entry in ledger["files"].items():
            # Another chat may be the one that saved the file.
            saved = {name: files[digest][name] for name in ("item", "items") if name in files.get(digest, {})}
            files[digest] = {**saved, **entry}
            if "items" in saved:
                files[digest]["items"] = {**saved["items"], **entry.get("items", {})}
        ledger["files"] = files
    return ledger


_ledger_lock = threading.Lock()


@contextlib.contextmanager
def _shared_with_processes(folder: Path | str):
    if sys.platform == "win32":
        import msvcrt
        with open(Path(folder) / f"{LEDGER_NAME}.lock", "a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    held = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield
    finally:
        os.close(held)


def _merged(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Two files can have the same bytes, so "made from nothing" never replaces
    known sources."""
    if not old:
        return new
    if new.get("sources") or not old.get("sources"):
        return {**{k: v for k, v in old.items() if k not in ("sources", "base", "incomplete")}, **new}
    return {**new, **old}


def write_ledger(workspace_dir: Path | str, entries: dict[str, dict[str, Any]],
                 digests: dict[str, list[Any]] | None = None, *,
                 unless_known: dict[str, dict[str, Any]] | None = None,
                 pipes: dict[str, dict[str, Any]] | None = None) -> None:
    """Add to the ledger. Agent code saves from its own thread, the app loop
    records ffmpeg runs, and shell commands record theirs from their own
    processes, hence the locks. ``unless_known`` entries only fill gaps.
    ``pipes`` is what one program of a command feeds the next. Raises OSError
    when the ledger can't be written."""
    def add(folder: Path | str, **parts: Any) -> None:
        added = {name: part for name, part in parts.items() if part}
        if not added:
            return
        with _shared_with_processes(folder), open(Path(folder) / LEDGER_NAME, "ab") as ledger:
            # A line of its own, even after one that was cut short.
            ledger.write(b"\n" + json.dumps(added).encode() + b"\n")

    with _ledger_lock:
        add(workspace_dir, files=entries, unless_known=unless_known, digests=digests, pipes=pipes)
        shared = _shared_folder(workspace_dir) if entries or unless_known else None
        if shared is not None:
            add(shared, files=entries, unless_known=unless_known)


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


# movie=logo.png[wm] and amovie='music.wav': files a filter opens itself.
_FILTER_INPUT = re.compile(r"(?:^|[;,\]\s])a?movie=(?:filename=)?(?:'([^']+)'|([^:'\[\],;]+))")


def _filter_inputs(argv: Sequence[str], cwd: Path) -> list[Path]:
    files: list[Path] = []
    for option, value in zip(argv, argv[1:]):
        if option in ("-filter_complex_script", "-filter_script", "-/filter_complex", "-/vf", "-/af"):
            try:
                value = _expand(value, cwd)[0].read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        elif not option.startswith(("-filter", "-lavfi", "-vf", "-af", "-i")):
            continue
        for quoted, plain in _FILTER_INPUT.findall(value):
            files.extend(_expand((quoted or plain).replace("\\", ""), cwd))
    return files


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
    return [*files, *_filter_inputs(argv, cwd)]


def _snapshot(paths: Iterable[Path]) -> dict[Path, tuple[int, ...] | None]:
    shot: dict[Path, tuple[int, ...] | None] = {}
    for p in paths:
        try:
            st = p.stat()
            shot[p] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns) if p.is_file() else None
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


# --- other programs -------------------------------------------------------------

# Named by commands, but not what a picture, clip or sound is made of.
_NOT_MEDIA = {".txt", ".lst", ".csv", ".json", ".xml", ".yaml", ".yml", ".log", ".md", ".sh", ".py", ".ps1",
              ".ttf", ".otf", ".ttc", ".woff", ".woff2", ".icc", ".icm", ".cube", ".srt", ".ass", ".vtt"}
# These change the files they are given, unless told to write elsewhere.
_IN_PLACE = {"mogrify", "jpegoptim", "optipng", "oxipng", "exiftool", "sips"}
_ELSEWHERE = {"-o", "-out", "--out", "--output"}
DOWNLOADERS = ("curl", "wget", "yt-dlp")


def _downloaded_as(program: str, argv: Sequence[str], name: str) -> bool:
    """Whether a file nobody named is this download: yt-dlp names its files by
    title, the others after the address."""
    if program == "yt-dlp":
        return True
    # curl keeps the address's escapes (my%20clip.mp4), wget undoes them.
    asked = {urllib.parse.urlsplit(t).path.rsplit("/", 1)[-1] for t in argv if "://" in t}
    asked |= {urllib.parse.unquote(name) for name in asked}
    return name in asked or re.sub(r"\.\d+$", "", name) in asked  # wget keeps an earlier one as is.


_WRITES_STDOUT = {"curl", "rsvg-convert", "cjpeg", "djpeg", "jpegtran", "gifsicle"}
_FOLDER_CAP = 5000


def _token_paths(token: str, cwd: Path) -> list[Path]:
    """The files one argument may name: ``in.png``, ``--out=in.png``,
    ``png:out``, ``in.gif[0]``, ``image=@in.png``, ``@list.txt``, ``'*.png'``."""
    if not token or len(token) > 4096 or "\n" in token or "://" in token:
        return []
    names = [token]
    option = re.match(r"-[\w-]+=(.+)", token)
    if option:
        names = [option[1]]
    elif token.startswith("-"):
        return []
    field = re.match(r"[\w.-]+=@?([^;]+)", token)
    if field:
        names.append(field[1])
    prefixed = re.match(r"[A-Za-z][\w+-]+:(.+)", token)
    if prefixed:
        names.append(prefixed[1])
    paths: dict[Path, None] = {}
    for name in names:
        if name.startswith("@"):
            name = name[1:]
            with contextlib.suppress(OSError, UnicodeDecodeError):
                listing = cwd / name
                if listing.is_file() and listing.stat().st_size < _LIST_FILE_MAX_BYTES:
                    paths.update((cwd / line.strip().strip("'\""), None)
                                 for line in listing.read_text(encoding="utf-8").splitlines() if line.strip())
        for spelling in dict.fromkeys((name, re.sub(r"\[[^\]]*\]$", "", name))):
            if not spelling:
                continue
            if any(c in spelling for c in "*?") and not os.path.lexists(cwd / spelling):
                found = sorted(_glob.glob(str(cwd / spelling)))
                paths.update(dict.fromkeys(map(Path, found[:_SEQUENCE_CAP])))
            else:
                paths.update(dict.fromkeys(_expand(spelling, cwd)))
    return list(paths)


def _made_from_name(stem: str, name: str) -> bool:
    """Whether a program asked for ``name`` writes files called ``stem``:
    page.png as page-0.png, photo.png as photo-fs8.png."""
    return bool(name) and stem.startswith(name) and bool(re.fullmatch(r"([-_.]\d+|\d{3,}|-(fs8|or8))?", stem[len(name):]))


class ProgramTrace:
    """Before/after view of one run of a program that names its files as
    arguments. A named file that didn't change was read; one that did was
    written, and is a source too when the program edits files in place or the
    command names it twice."""

    def __init__(self, program: str, argv: Sequence[str], cwd: Path):
        self.argv, self.cwd = argv, cwd
        named = [p for token in argv for p in _token_paths(token, cwd)]
        self._times = {p: named.count(p) for p in dict.fromkeys(named)} if len(named) < 500 else dict.fromkeys(named, 1)
        self._named = named
        # ImageMagick reads as it goes: a file given to -write is made of what
        # was named before it.
        self._midway = [(token, sum(len(_token_paths(t, cwd)) for t in argv[:i]))
                        for i, token in enumerate(argv[1:], start=1) if argv[i - 1] in ("-write", "+write")]
        self._written_midway: dict[Path, int] = {}
        self._before = _snapshot(self._times)
        self.inputs = [p for p, state in self._before.items() if state is not None and p.suffix.lower() not in _NOT_MEDIA]
        self._in_place = ((program in _IN_PLACE or (program in ("magick", "gm") and argv[:1] == ["mogrify"])
                           or (program == "gifsicle" and bool({"-b", "--batch"} & set(argv))))
                          and not any(t in _ELSEWHERE or t.startswith("--output=") for t in argv))
        self._folders = {cwd: None}
        for path in self._times:
            self._folders[path if path.is_dir() else path.parent] = None
        self._listed = self._listing()

    def _listing(self) -> dict[Path, tuple[int, ...] | None]:
        found: dict[Path, tuple[int, ...] | None] = {}
        # A folder the program made (wget -P new) is there the second time.
        for folder in dict.fromkeys([*self._folders, *(p for p in self._times if p.is_dir())]):
            with contextlib.suppress(OSError):
                with os.scandir(folder) as entries:
                    files = [Path(e.path) for e in entries if e.is_file()]
                if len(files) <= _FOLDER_CAP:
                    found.update(_snapshot(files))
        return found

    def _named_outputs(self) -> list[Path]:
        # Patterns (frames/%03d.png) name files that exist only now.
        now = dict.fromkeys([*self._times, *(p for t in self.argv if _SEQUENCE.search(t) for p in _token_paths(t, self.cwd))])
        return [p for p, state in _snapshot(now).items() if state is not None and state != self._before.get(p)]

    def _read_before(self, target: Path, read: list[Path]) -> list[Path]:
        so_far = self._written_midway.get(target)
        return read if so_far is None else [p for p in read if p in self._named[:so_far]]

    def written(self) -> tuple[dict[Path, list[Path]], dict[Path, list[Path] | None]]:
        """Files written, each with the files it was made from: those the command
        named, and those only the program did (page-0.png for page.png). None
        for a new file that matches nothing the command named."""
        outputs = self._named_outputs()
        # Now that the files a pattern (early-%02d.png) names are there.
        self._written_midway = {p: so_far for token, so_far in self._midway for p in _token_paths(token, self.cwd)}
        read = [p for p in self.inputs if p not in outputs or self._times[p] > 1]
        named: dict[Path, list[Path]] = {}
        for path in outputs:
            if path in self._written_midway:
                named[path] = self._read_before(path, read)
            elif path in self.inputs and (self._in_place or not read):
                named[path] = [path]
            else:
                named[path] = read
        other: dict[Path, list[Path] | None] = {}
        targets = {p.stem: p for p in self._times if p not in self.inputs}
        for path, state in self._listing().items():
            if path in named or path in self._times or state is None or state == self._listed.get(path):
                continue
            target = next((t for stem, t in targets.items() if _made_from_name(path.stem, stem)), None)
            if target is not None:
                other[path] = self._read_before(target, read)
            else:
                own = [p for p in self.inputs if _made_from_name(path.stem, p.stem)]
                other[path] = own[:1] or None
        return named, other


# --- running a program ----------------------------------------------------------

def _run(argv: Sequence[str]) -> int:
    """Run a program as if it had been started directly: same input, output and
    open files, signals passed on, and its own way of ending."""
    child = subprocess.Popen(argv, close_fds=False)
    for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT"):
        if hasattr(signal, name):
            # A Windows console already delivers Ctrl+C to every program in it.
            signal.signal(getattr(signal, name), signal.SIG_IGN if sys.platform == "win32"
                          else lambda number, _frame: child.send_signal(number))
    code = child.wait()
    return 128 - code if code < 0 else code


def _input_digests(workspace: str, paths: Iterable[Path]) -> tuple[dict[Path, str], dict[str, list[Any]]]:
    """Content hashes of these files, and what to remember of the large ones:
    path -> [file identity, hash], good until the file is changed or replaced."""
    known: dict[str, Any] | None = None
    found: dict[Path, str] = {}
    remember: dict[str, list[Any]] = {}
    for given in dict.fromkeys(paths):
        path = given.resolve()
        if not path.is_file():
            continue
        st = path.stat()
        identity = [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        remembered, digest = None, None
        if st.st_size >= _REMEMBERED_BYTES:
            known = _read(workspace)["digests"] if known is None else known
            remembered, digest = known.get(str(path)) or (None, None)
        if remembered != identity:
            digest = file_digest(path)
            if digest and st.st_size >= _REMEMBERED_BYTES:
                remember[str(path)] = [identity, digest]
        if digest:
            found[given] = digest
    return found, remember


def _redirected(fd: int) -> Path | None:
    """The file a shell connected here (``> out.png``)."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        if sys.platform == "win32":
            import ctypes
            import msvcrt
            name = ctypes.create_unicode_buffer(32768)
            find = ctypes.windll.kernel32.GetFinalPathNameByHandleW
            find.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
            return Path(name.value.removeprefix("\\\\?\\")) if find(msvcrt.get_osfhandle(fd), name, len(name), 0) else None
        if sys.platform == "darwin":
            import fcntl
            return Path(os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).split(b"\0", 1)[0]))  # F_GETPATH
        return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        return None


def _pipe_name(fd: int) -> str | None:
    """A name for the pipe here that the program at its other end finds too;
    empty when there is a pipe but no such name, as on Windows."""
    try:
        info = os.fstat(fd)
        if not stat.S_ISFIFO(info.st_mode):
            return None
        if sys.platform == "win32":
            return ""
        if sys.platform != "darwin":
            return str(info.st_ino)
        # There each end has its own number, and libproc knows both.
        import ctypes
        import struct
        data = ctypes.create_string_buffer(512)
        size = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidfdinfo(os.getpid(), fd, 6, data, 512)
        return "-".join(map(str, sorted(struct.unpack_from("<QQ", data.raw, 160)))) if size >= 176 else ""
    except OSError:
        return None


class CommandTrace:
    """One media program started by a shell command: what it read, wrote, was
    fed through a pipe, and fed to the next program."""

    def __init__(self, workspace: str, command: str, program: str, argv: Sequence[str], cwd: Path):
        self.workspace, self.command, self.argv = workspace, command, argv
        self.name = Path(program).name.lower().removesuffix(".exe")
        self.trace = FfmpegTrace(argv, cwd) if self.name == "ffmpeg" else ProgramTrace(self.name, argv, cwd)
        inputs = [p for p in self.trace.inputs if p.is_file()]
        dash = any(t in ("-", "/dev/stdin", "/dev/stdout") or t.endswith(":-") or t.startswith("pipe:") for t in argv)
        self.fed_by = None
        if self.name == "ffmpeg":  # It says which way each one goes.
            reads = any(o == "-i" and (v in ("-", "/dev/stdin") or v.startswith("pipe:")) for o, v in zip(argv, argv[1:]))
        else:
            reads = dash or not inputs
        if reads:
            fed = _redirected(0)
            if fed is not None and fed.suffix.lower() not in _NOT_MEDIA:
                inputs.append(fed)
            self.fed_by = _pipe_name(0)
        self.inputs = inputs
        self.digests, self.remember = _input_digests(workspace, inputs)
        # Read from the network.
        self.unseen = self.name == "ffmpeg" and any(
            option == "-i" and "://" in value for option, value in zip(argv, argv[1:]))
        self.output = _redirected(1)
        self._output_before = _snapshot([self.output] if self.output else [])
        feeds = _pipe_name(1) if dash or self.name in _WRITES_STDOUT else None
        if feeds:
            write_ledger(workspace, {}, pipes={f"{command}:{feeds}": {
                **self._entry(inputs), "fed_by": self.fed_by, "incomplete": self.unseen}})

    def _entry(self, sources: Iterable[Path]) -> dict[str, Any]:
        keys = [self.digests[p] for p in sources if p in self.digests]
        return {"sources": list(dict.fromkeys(keys)),
                **({"imported": True} if self.name in DOWNLOADERS and not keys else {})}

    def _piped(self) -> dict[str, Any] | None:
        """What came through the pipe, back to the first program that fed it."""
        pipes = _read(self.workspace)["pipes"]
        sources: list[str] = []
        entry, imported, incomplete, seen = pipes.get(f"{self.command}:{self.fed_by}"), False, False, set()
        if entry is None:
            return None
        while entry is not None and id(entry) not in seen:
            seen.add(id(entry))
            sources = [*entry["sources"], *sources]
            imported = imported or entry.get("imported", False)
            incomplete = incomplete or entry.get("incomplete", False)
            before = entry.get("fed_by")
            entry = pipes.get(f"{self.command}:{before}")
            incomplete = incomplete or (before is not None and entry is None)
        return {"sources": sources, "incomplete": incomplete, **({"imported": True} if imported and not sources else {})}

    def record(self) -> None:
        if isinstance(self.trace, FfmpegTrace):
            named: dict[Path, list[Path]] = {p: self.inputs for p in self.trace.outputs()}
            other: dict[Path, list[Path] | None] = {}
        else:
            named, other = self.trace.written()
        if self.output and _snapshot([self.output]) != self._output_before:
            named[self.output] = [p for p in self.inputs if p != self.output]
        if not named and not other:
            return
        piped = self._piped() if self.fed_by is not None else None
        # Fed by something this can't see: not "made from nothing", and not
        # made only of what was seen.
        unseen = self.unseen or (self.fed_by is not None and (piped is None or piped.pop("incomplete")))

        def entries(made: dict[Path, list[Path] | None]) -> dict[str, dict[str, Any]]:
            found: dict[str, dict[str, Any]] = {}
            for path, sources in made.items():
                if path.suffix.lower() in _NOT_MEDIA or (sources is None and not (
                        self.name in DOWNLOADERS and _downloaded_as(self.name, self.argv, path.name))):
                    continue
                entry = self._entry(sources or [])
                if piped:
                    entry = {**piped, **entry, "sources": list(dict.fromkeys([*piped["sources"], *entry["sources"]]))}
                digest = file_digest(path)
                if not digest or entry["sources"] == [digest]:
                    continue
                entry["sources"] = [k for k in entry["sources"] if k != digest]
                if unseen and entry["sources"]:
                    entry["incomplete"] = True
                if entry["sources"] or entry.get("imported") or not unseen:
                    found[digest] = entry
            return found

        # A downloader names its own files; any other program's extra files are
        # matched by name, which another program's own record outranks.
        if self.name in DOWNLOADERS:
            write_ledger(self.workspace, entries({**other, **named}), self.remember)
        else:
            write_ledger(self.workspace, entries(named), self.remember, unless_known=entries(other))


def main(program: str, *argv: str) -> int:
    trace = None
    try:
        trace = CommandTrace(os.environ["FILE_SOURCES_WORKSPACE"], os.environ["FILE_SOURCES_COMMAND"],
                             program, argv, Path.cwd())
    except Exception:  # Lineage is a record, never a reason to fail the call.
        pass
    code = _run([program, *argv])
    if trace is not None:
        with contextlib.suppress(Exception):
            trace.record()
    return code


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
