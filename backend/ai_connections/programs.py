"""Vendor programs Stimma runs for plan connections, and Stimma's managed copies of them.

Layout under the programs root (the app data dir, or the headless volume)::

    programs/<name>/versions/<version>/<binary>   one folder per downloaded version
    programs/<name>/current                       the version new launches use
    programs/<name>/home/                         the program's own sign-in home (Claude Code's always)

Switching versions rewrites ``current`` atomically. A running process keeps
the binary it started from, so an update never disturbs a session in flight.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

from core.logging import get_logger

log = get_logger(__name__)

VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.]+)?$")
ProgressFn = Callable[[int], None]


class ConnectionError_(Exception):
    """A failure the user should see: ``code`` is stable, ``message`` is one plain sentence."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def headless() -> bool:
    import headless_runtime

    return bool(headless_runtime.ENABLED)


def isolated() -> bool:
    """True when Stimma must ignore the user's own copies and sign-ins."""
    return os.environ.get("STIMMA_HARNESS_ISOLATED") == "1" or headless()


def data_root() -> Path:
    if headless():
        import headless_runtime

        return Path(headless_runtime.ROOT)
    import app_dirs

    return app_dirs.get_data_dir()


def programs_root() -> Path:
    return data_root() / "programs"


def state_path() -> Path:
    return data_root() / "ai-connections.json"


# ---------------------------------------------------------------------------
# Which connections the user turned on in Stimma
# ---------------------------------------------------------------------------


def _read_state() -> dict:
    try:
        return json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}


def is_enabled(kind: str) -> bool:
    return bool(_read_state().get(kind, {}).get("enabled"))


def set_enabled(kind: str, enabled: bool) -> None:
    state = _read_state()
    state.setdefault(kind, {})["enabled"] = enabled
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(state, indent=2))


def _atomic_write(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode())


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------


def version_key(version: str) -> tuple:
    """Sort key for dotted versions; a pre-release sorts below its release."""
    parts = re.split(r"[-+]", version, maxsplit=1)
    nums = tuple(int(p) if p.isdigit() else 0 for p in parts[0].split("."))
    return nums + ((1,) if len(parts) == 1 else (0, parts[1]))


def is_newer(candidate: Optional[str], current: Optional[str]) -> bool:
    if not candidate or not current:
        return bool(candidate and not current)
    try:
        return version_key(candidate) > version_key(current)
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Running programs
# ---------------------------------------------------------------------------


@dataclass
class RunResult:
    code: int
    stdout: str
    stderr: str


async def run(argv: list[str], *, env: Optional[dict] = None, cwd: Optional[Path] = None,
              timeout: float = 30.0, stdin: Optional[bytes] = None) -> RunResult:
    """Run a program to completion and capture its output. Kills it on timeout."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        cwd=str(cwd) if cwd else None,
        **new_group_kwargs(),
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        kill_tree(proc)
        await proc.wait()
        raise
    return RunResult(proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


def new_group_kwargs() -> dict:
    """Start a child in its own process group so cancel can stop everything it spawned."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_tree(proc) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


_version_cache: dict[tuple[str, float], Optional[str]] = {}


async def program_version(path: Path, env: Optional[dict] = None) -> Optional[str]:
    """The program's own ``--version``, cached per binary file."""
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return None
    if key in _version_cache:
        return _version_cache[key]
    version = None
    try:
        res = await run([str(path), "--version"], env=env, timeout=20)
        m = re.search(r"\d+(?:\.\d+){1,3}(?:-[0-9A-Za-z.]+)?", res.stdout or res.stderr)
        version = m.group(0) if m else None
    except (OSError, asyncio.TimeoutError):
        version = None
    _version_cache[key] = version
    return version


ANSI_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x1b[=>]")
URL_RE = re.compile(r"https://[^\s\"'<>\x1b\x07]+")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def find_url(text: str, must_contain: tuple[str, ...] = ()) -> Optional[str]:
    for m in URL_RE.finditer(strip_ansi(text)):
        url = m.group(0).rstrip(".,);]")
        if not must_contain or any(s in url for s in must_contain):
            return url
    return None


def user_paths(*candidates: Path) -> list[Path]:
    """Existing executable files among the candidates."""
    return [p for p in candidates if p.is_file() and os.access(p, os.X_OK)]


def which(name: str) -> Optional[Path]:
    found = shutil.which(name)
    return Path(found) if found else None


# Commands a program may run to open a web page. Each gets a stand-in that
# records the address instead.
BROWSER_OPENERS = ("xdg-open", "x-www-browser", "www-browser", "sensible-browser",
                   "gnome-open", "kde-open", "wslview", "open")


# Claude Code honors $BROWSER on every platform. On Windows the stand-in
# is a batch file: the address holds "&" and "%", so it goes through delayed
# expansion, which cmd never re-parses.
WINDOWS_RECORDER = "\r\n".join((
    "@echo off",
    "setlocal DisableDelayedExpansion",
    'set "u=%~1"',
    "if not defined STIMMA_AUTH_URL_FILE exit /b 0",
    "setlocal EnableDelayedExpansion",
    '>>"%STIMMA_AUTH_URL_FILE%" echo(!u!',
    "exit /b 0",
    "",
))
POSIX_RECORDER = (
    "#!/bin/sh\n"
    '[ -n "$STIMMA_AUTH_URL_FILE" ] && printf \'%s\\n\' "$1" >> "$STIMMA_AUTH_URL_FILE"\n'
    "exit 0\n"
)


def browser_shim() -> Path:
    """The stand-in a program opens a browser with; its folder also holds the openers' stand-ins.

    Stimma never opens a browser for a sign-in: the program hands the address
    to a stand-in, which appends it to ``$STIMMA_AUTH_URL_FILE`` and opens
    nothing, and the app opens it once, in the browser the person is using
    (which may be on another device). On Windows only ``$BROWSER`` can be
    replaced (the fallback, rundll32, comes from the system folder), so the
    folder holds just the batch-file recorder.
    """
    shim_dir = data_root() / "ai-connections-bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        shim = shim_dir / "record-browser.cmd"
        if not shim.exists() or shim.read_bytes() != WINDOWS_RECORDER.encode():
            _atomic_write_bytes(shim, WINDOWS_RECORDER.encode())
        return shim
    for name in ("record-browser", *BROWSER_OPENERS):
        shim = shim_dir / name
        if not shim.exists() or shim.read_text() != POSIX_RECORDER:
            _atomic_write(shim, POSIX_RECORDER)
        shim.chmod(0o755)
    return shim_dir / "record-browser"


def without_browser(env: dict, url_file: Path) -> dict:
    """``env`` changed so the program records the sign-in address instead of opening a browser."""
    env = dict(env)
    recorder = browser_shim()
    env["STIMMA_AUTH_URL_FILE"] = str(url_file)
    env["BROWSER"] = str(recorder)
    if sys.platform != "win32":
        env["PATH"] = os.pathsep.join([str(recorder.parent), env.get("PATH") or os.defpath])
    return env


def recorded_url(url_file: Path, must_contain: tuple[str, ...] = ()) -> Optional[str]:
    """The newest address a program handed the browser stand-ins, if any."""
    try:
        text = url_file.read_text(errors="replace")
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        url = find_url(line, must_contain)
        if url:
            return url
    return None


# ---------------------------------------------------------------------------
# Platforms
# ---------------------------------------------------------------------------


def os_arch() -> tuple[str, str]:
    """("darwin"|"linux"|"win32", "x64"|"arm64")."""
    system = platform.system()
    os_name = {"Darwin": "darwin", "Linux": "linux", "Windows": "win32"}.get(system)
    if not os_name:
        raise ConnectionError_("unsupported_platform", "This computer isn't supported.")
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "x64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        raise ConnectionError_("unsupported_platform", "This computer isn't supported.")
    if os_name == "darwin" and arch == "x64":
        try:
            out = subprocess.run(["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True, timeout=5)
            if out.stdout.strip() == "1":
                arch = "arm64"
        except (OSError, subprocess.SubprocessError):
            pass
    if os_name == "win32" and os.environ.get("PROCESSOR_ARCHITECTURE", "").upper() == "ARM64":
        arch = "arm64"
    return os_name, arch


def is_musl() -> bool:
    if platform.system() != "Linux":
        return False
    if any(Path(p).exists() for p in ("/lib/libc.musl-x86_64.so.1", "/lib/libc.musl-aarch64.so.1")):
        return True
    try:
        out = subprocess.run(["ldd", "/bin/ls"], capture_output=True, text=True, timeout=5)
        return "musl" in (out.stdout + out.stderr)
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------------------
# Managed copies
# ---------------------------------------------------------------------------


@dataclass
class Release:
    version: str
    url: str
    checksum: str  # hex digest of the downloaded file
    algorithm: str = "sha256"
    size: Optional[int] = None
    archive_member: Optional[str] = None  # the program's file inside a .tar.gz download


class ManagedProgram:
    """Stimma's own copy of one vendor program."""

    def __init__(self, name: str, binary: str):
        self.name = name
        self.binary = binary + (".exe" if sys.platform == "win32" else "")
        self._lock = asyncio.Lock()

    @property
    def dir(self) -> Path:
        return programs_root() / self.name

    @property
    def home(self) -> Path:
        path = self.dir / "home"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def current_version(self) -> Optional[str]:
        try:
            version = (self.dir / "current").read_text().strip()
        except OSError:
            return None
        if not VERSION_RE.match(version) or not self.path_for(version).is_file():
            return None
        return version

    def path_for(self, version: str) -> Path:
        return self.dir / "versions" / version / self.binary

    def current_path(self) -> Optional[Path]:
        version = self.current_version()
        return self.path_for(version) if version else None

    async def install(self, release: Release, progress: Optional[ProgressFn] = None) -> Path:
        """Download, verify and switch to ``release``. Safe to call concurrently."""
        if not VERSION_RE.match(release.version):
            raise ConnectionError_("install_failed", "The download didn't look right. Try again later.")
        async with self._lock:
            target = self.path_for(release.version)
            if not target.is_file():
                await self._download(release, target, progress)
            self.activate(release.version)
            self.prune()
            return target

    def activate(self, version: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.dir / "current", version + "\n")

    def prune(self, keep: int = 2) -> None:
        """Keep the current version and the newest others, up to ``keep`` in all."""
        versions_dir = self.dir / "versions"
        if not versions_dir.is_dir():
            return
        current = self.current_version()
        names = [p.name for p in versions_dir.iterdir() if p.is_dir() and VERSION_RE.match(p.name)]
        names.sort(key=version_key, reverse=True)
        others = [n for n in names if n != current]
        keepers = {current} | set(others[: max(keep - 1, 0)])
        for name in names:
            if name not in keepers:
                shutil.rmtree(versions_dir / name, ignore_errors=True)
        for leftover in versions_dir.glob(".partial-*"):
            if time.time() - leftover.stat().st_mtime > 3600:
                shutil.rmtree(leftover, ignore_errors=True)

    async def _download(self, release: Release, target: Path, progress: Optional[ProgressFn]) -> None:
        versions_dir = target.parent.parent
        versions_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=versions_dir, prefix=".partial-"))
        try:
            staged = staging / self.binary
            payload = staging / "download" if release.archive_member else staged
            await download(release.url, payload, checksum=release.checksum, algorithm=release.algorithm,
                           size=release.size, progress=progress)
            if release.archive_member:
                await asyncio.to_thread(extract_member, payload, release.archive_member, staged)
                payload.unlink(missing_ok=True)
            staged.chmod(0o755)
            final_dir = target.parent
            if final_dir.exists():
                shutil.rmtree(final_dir, ignore_errors=True)
            os.replace(staging, final_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)


def extract_member(archive: Path, member: str, dest: Path) -> None:
    """Copy one regular file out of a .tar.gz without trusting any other entry."""
    import tarfile

    try:
        with tarfile.open(archive, "r:gz") as tar:
            info = tar.getmember(member)
            if not info.isfile():
                raise KeyError(member)
            src = tar.extractfile(info)
            if src is None:
                raise KeyError(member)
            with src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
    except (KeyError, tarfile.TarError, OSError):
        dest.unlink(missing_ok=True)
        raise ConnectionError_("install_failed", "The download didn't check out. Try again.")


def _user_agent() -> str:
    try:
        from user_agent import get_app_version

        return f"Stimma/{get_app_version()}"
    except Exception:
        return "Stimma"


def http_client(timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, read=60.0),
        follow_redirects=True,
        headers={"User-Agent": _user_agent()},
    )


async def fetch_text(url: str) -> str:
    async with http_client() as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


async def download(url: str, dest: Path, *, checksum: str, algorithm: str = "sha256",
                   size: Optional[int] = None, progress: Optional[ProgressFn] = None) -> None:
    """Stream ``url`` to ``dest``, checking its digest (and size when known)."""
    if algorithm not in ("sha256", "sha512"):
        raise ValueError(algorithm)
    digest = hashlib.new(algorithm)
    done = 0
    last_pct = -1
    try:
        async with http_client() as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                total = size or int(resp.headers.get("content-length") or 0) or None
                with open(dest, "wb") as f:
                    async for chunk in resp.aiter_bytes(1 << 20):
                        f.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        if progress and total:
                            pct = min(99, done * 100 // total)
                            if pct != last_pct:
                                last_pct = pct
                                progress(pct)
    except httpx.HTTPError as exc:
        dest.unlink(missing_ok=True)
        log.warning("program download failed", url=url, error=str(exc))
        raise ConnectionError_("download_failed", "The download didn't finish. Check your connection and try again.")
    if (size and done != size) or digest.hexdigest() != checksum.lower():
        dest.unlink(missing_ok=True)
        log.warning("program download failed verification", url=url, size=done)
        raise ConnectionError_("install_failed", "The download didn't check out. Try again.")
    if progress:
        progress(100)


# ---------------------------------------------------------------------------
# Background updates of managed copies
# ---------------------------------------------------------------------------

UPDATE_INTERVAL = 12 * 3600
_updaters: list[Callable[[], Awaitable[None]]] = []


def register_updater(fn: Callable[[], Awaitable[None]]) -> None:
    if fn not in _updaters:
        _updaters.append(fn)


async def update_loop(initial_delay: float = 60.0) -> None:
    """Keep Stimma's managed copies current. Runs for the life of the server."""
    from privacy_lockdown import is_privacy_lockdown_enabled

    from . import antigravity, claude  # noqa: F401  (registers their updaters)

    await asyncio.sleep(initial_delay)
    while True:
        if not is_privacy_lockdown_enabled():
            for fn in list(_updaters):
                try:
                    await fn()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("managed program update failed", exc_info=True)
        await asyncio.sleep(UPDATE_INTERVAL)
