"""Isolated subprocess worker for rendering Scalable Images (doodla programs).

User/agent drawing programs NEVER execute in the main FastAPI/agent process.
Every preview, library render, and production export spawns a fresh subprocess
with a stripped environment, disabled networking, restricted builtins/imports,
read-only staged inputs, pixel limits, and a hard wall-clock SIGKILL timeout.
"""

from __future__ import annotations

import asyncio
import builtins as py_builtins
import inspect
import json
import linecache
import logging
import math
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import traceback
import types
import typing
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent
RENDER_FONTS_DIR = BACKEND_DIR / "render_fonts"

MAX_SOURCE_BYTES = 512 * 1024  # 512 KiB
MAX_OUTPUT_EDGE = 16384
MAX_WEBP_EDGE = 16383  # libwebp/Pillow 14-bit dimension limit
MAX_OUTPUT_PIXELS = 100_000_000  # 100 MP
MAX_OUTPUT_FILE_BYTES = 256 * 1024 * 1024  # 256 MiB per rendered image
MAX_RESPONSE_JSON_BYTES = 4 * 1024 * 1024  # 4 MiB JSON response cap
MAX_STDERR_CAPTURE_BYTES = 64 * 1024  # 64 KiB diagnostic stderr cap
DEFAULT_WORKER_MEMORY_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB address space cap
DEFAULT_PREVIEW_TIMEOUT = 30.0
DEFAULT_RENDER_TIMEOUT = 60.0
DEFAULT_EXPORT_TIMEOUT = 120.0


def max_edge_for_format(fmt: str | None) -> int:
    """Return the maximum supported pixel edge for an output image format."""
    if (fmt or "").strip().lower() == "webp":
        return MAX_WEBP_EDGE
    return MAX_OUTPUT_EDGE


_BWRAP_AVAILABLE: bool | None = None

ALLOWED_PROGRAM_MODULES = frozenset({
    "doodla",
    "math",
    "cmath",
    "random",
    "colorsys",
    "itertools",
    "functools",
    "collections",
    "dataclasses",
    "typing",
    "statistics",
    "decimal",
    "fractions",
    "string",
    "re",
    "json",
    "copy",
    "enum",
    "operator",
    "bisect",
    "heapq",
    "textwrap",
    "unicodedata",
    "numpy",
})


class ScalableImageWorkerError(RuntimeError):
    """Base error raised when rendering a Scalable Image fails."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str = "WorkerError",
        file: str | None = None,
        line: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.file = file
        self.line = line


class ScalableImageProgramError(ScalableImageWorkerError):
    """Error raised inside a drawing program, pointing at file:line."""


class ScalableImageSandboxError(ScalableImageWorkerError):
    """Drawing program attempted a disallowed import, file access, or network call."""


class ScalableImageTimeoutError(ScalableImageWorkerError):
    """Drawing program exceeded its wall-clock render timeout and was killed."""


def _bwrap_path() -> str | None:
    if sys.platform != "linux":
        return None
    return shutil.which("bwrap")


def _can_use_bwrap() -> bool:
    global _BWRAP_AVAILABLE
    if _BWRAP_AVAILABLE is not None:
        return _BWRAP_AVAILABLE
    bwrap = _bwrap_path()
    if not bwrap:
        _BWRAP_AVAILABLE = False
        return False
    try:
        probe = subprocess.run(
            [
                bwrap,
                "--unshare-net",
                "--unshare-ipc",
                "--unshare-pid",
                "--unshare-uts",
                "--ro-bind", "/", "/",
                "--proc", "/proc",
                "--dev", "/dev",
                "/bin/true",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
        _BWRAP_AVAILABLE = probe.returncode == 0
    except Exception:
        _BWRAP_AVAILABLE = False
    if not _BWRAP_AVAILABLE:
        log.warning("bwrap unavailable or restricted in this environment; refusing to run without OS sandbox")
    return _BWRAP_AVAILABLE


def _python_package_ro_dirs() -> list[Path]:
    """Read-only Python stdlib / site-packages directories (including overlay venvs, never BACKEND_DIR)."""
    dirs: list[Path] = []
    backend_resolved = BACKEND_DIR.resolve()
    for raw in (
        sys.base_prefix,
        sys.prefix,
        sys.base_exec_prefix,
        sys.exec_prefix,
        str(Path(sys.executable).parent),
        str(Path(sys.executable).resolve().parent),
        getattr(sys, "_MEIPASS", None),
    ):
        if not raw:
            continue
        for p in (Path(raw), Path(raw).resolve()):
            if p.exists() and p != backend_resolved:
                dirs.append(p)
    for entry in sys.path:
        if not entry:
            continue
        try:
            p = Path(entry).resolve()
        except OSError:
            continue
        if not p.is_dir() or p == backend_resolved:
            continue
        if p.name in ("site-packages", "dist-packages") or "/lib/python" in p.as_posix():
            dirs.append(p)
    return dirs


def _runtime_ro_binds() -> list[str]:
    """Read-only host directories needed for the Python interpreter and doodla wheel."""
    candidates: list[Path] = []
    for p in (
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/etc/fonts",
        "/etc/ld.so.cache",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/var/cache/fontconfig",
    ):
        path = Path(p)
        if path.exists():
            candidates.append(path)
    candidates.extend(_python_package_ro_dirs())
    seen: set[str] = set()
    ordered: list[str] = []
    for path in candidates:
        s = str(path)
        if s not in seen:
            seen.add(s)
            ordered.append(s)
    return ordered


def _macos_seatbelt_profile(
    *,
    in_dir: Path,
    out_dir: Path,
    work_dir: Path,
    worker_file: Path,
    fonts_dir: Path | None,
) -> str:
    def _esc(p: Path) -> str:
        return str(p.resolve()).replace("\\", "\\\\").replace('"', '\\"')

    ro_subpaths = [
        "/usr",
        "/System",
        "/Library",
        "/private/var/db",
        "/dev",
        *(str(p) for p in _python_package_ro_dirs()),
        str(in_dir.resolve()),
    ]
    if fonts_dir is not None and fonts_dir.is_dir():
        ro_subpaths.append(str(fonts_dir.resolve()))

    ro_clauses = " ".join(f'(subpath "{_esc(Path(p))}")' for p in dict.fromkeys(ro_subpaths))
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(deny network*)\n"
        "(allow process-exec)\n"
        "(allow process-fork)\n"
        "(allow signal (target self))\n"
        "(allow sysctl-read)\n"
        "(allow mach-lookup)\n"
        f'(allow file-read* (literal "/") (literal "{_esc(worker_file)}") {ro_clauses})\n'
        f'(allow file-read* file-write* (subpath "{_esc(out_dir)}") (subpath "{_esc(work_dir)}"))\n'
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero"))\n'
    )


def _clean_worker_env(
    work_dir: str,
    *,
    fonts_dir: str | None,
    cpu_limit: int,
    memory_limit_bytes: int,
    include_backend_pythonpath: bool,
) -> dict[str, str]:
    try:
        mem_limit = int(memory_limit_bytes)
    except (TypeError, ValueError) as exc:
        raise ScalableImageSandboxError(
            f"Invalid worker memory limit: {exc}",
            error_type="SandboxError",
        ) from exc
    if mem_limit <= 0:
        raise ScalableImageSandboxError(
            f"Worker memory limit must be positive, got {mem_limit}.",
            error_type="SandboxError",
        )
    env: dict[str, str] = {
        "HOME": work_dir,
        "TMPDIR": work_dir,
        "TEMP": work_dir,
        "TMP": work_dir,
        "PYTHONUNBUFFERED": "1",
        "RAYON_NUM_THREADS": str(min(4, max(1, os.cpu_count() or 2))),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "STIMMA_SCALABLE_CPU_LIMIT": str(max(1, int(cpu_limit))),
        "STIMMA_SCALABLE_MEMORY_LIMIT_BYTES": str(mem_limit),
    }
    if fonts_dir:
        env["STIMMA_SCALABLE_FONTS_DIR"] = fonts_dir
    if include_backend_pythonpath:
        env["PYTHONPATH"] = str(BACKEND_DIR)
    for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "COMSPEC"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _stage_inputs_readonly(
    request: dict[str, Any],
    *,
    in_dir: Path,
    sandbox_in_prefix: Path,
    sandbox_out_path: Path,
) -> dict[str, Any]:
    """Copy caller-approved images and fonts into ``in_dir`` and rewrite request paths."""
    worker_req = dict(request)
    worker_req["output_path"] = str(sandbox_out_path)

    staged_images_in = request.get("staged_images") or {}
    rewritten_images: dict[str, Any] = {}
    img_dir = in_dir / "images"
    img_counter = 0

    def _copy_image(raw_path: str) -> str:
        nonlocal img_counter
        src = Path(raw_path)
        if not src.is_file():
            raise FileNotFoundError(f"Staged input image missing: {src.name}")
        img_dir.mkdir(parents=True, exist_ok=True)
        suffix = src.suffix.lower() if src.suffix and len(src.suffix) <= 10 else ".img"
        name = f"img_{img_counter:04d}{suffix}"
        img_counter += 1
        dest = img_dir / name
        shutil.copyfile(src, dest)
        if os.name == "posix":
            os.chmod(dest, 0o444)
        return str(sandbox_in_prefix / "images" / name)

    for key, val in staged_images_in.items():
        if isinstance(val, list):
            rewritten_images[key] = [_copy_image(p) for p in val]
        elif val is not None:
            rewritten_images[key] = _copy_image(val)
    worker_req["staged_images"] = rewritten_images

    pinned_fonts_in = request.get("pinned_fonts") or []
    rewritten_fonts: list[dict[str, Any]] = []
    font_dir = in_dir / "fonts"
    for idx, entry in enumerate(pinned_fonts_in):
        font_dir.mkdir(parents=True, exist_ok=True)
        if "data" in entry and entry["data"] is not None:
            raw_fname = str(entry.get("filename") or f"font_{idx:04d}.ttf")
            raw_suffix = Path(raw_fname).suffix.lower()
            suffix = raw_suffix if raw_suffix and len(raw_suffix) <= 10 else ".ttf"
            name = f"font_{idx:04d}{suffix}"
            dest = font_dir / name
            dest.write_bytes(bytes(entry["data"]))
        else:
            src = Path(entry["path"])
            if not src.is_file():
                raise FileNotFoundError(f"Pinned font file missing: {entry.get('filename') or src.name}")
            suffix = src.suffix.lower() if src.suffix and len(src.suffix) <= 10 else ".ttf"
            name = f"font_{idx:04d}{suffix}"
            dest = font_dir / name
            shutil.copyfile(src, dest)
        if os.name == "posix":
            os.chmod(dest, 0o444)
        sanitized_entry = {k: v for k, v in entry.items() if k != "data"}
        sanitized_entry["path"] = str(sandbox_in_prefix / "fonts" / name)
        rewritten_fonts.append(sanitized_entry)
    worker_req["pinned_fonts"] = rewritten_fonts
    return worker_req


def _make_readonly_tree(root: Path) -> None:
    if os.name != "posix" or not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        for fname in filenames:
            try:
                os.chmod(os.path.join(dirpath, fname), 0o444)
            except OSError:
                pass
        try:
            os.chmod(dirpath, 0o555)
        except OSError:
            pass


def _restore_writable_tree(root: Path) -> None:
    if os.name != "posix" or not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        try:
            os.chmod(dirpath, 0o700)
        except OSError:
            pass
        for fname in filenames:
            try:
                os.chmod(os.path.join(dirpath, fname), 0o600)
            except OSError:
                pass


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate the worker's entire process group, even if the group leader already exited."""
    if os.name == "posix" and proc.pid:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        except Exception:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass


def open_confined_root_fd(root_dir: Path) -> int:
    """Open ``root_dir`` with ``O_DIRECTORY | O_NOFOLLOW`` and return a pinned directory fd.

    Avoids ``Path.resolve()`` so the final path component is never followed if swapped to a symlink
    between check and open.
    """
    normalized = os.path.normpath(os.path.abspath(os.fspath(root_dir)))
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(normalized, flags)
    except OSError as exc:
        raise PermissionError(f"Cannot open output root directory safely: {exc}") from exc


def open_confined_write_fd(
    root_dir: Path | None,
    rel_path: Path,
    *,
    mode: int = 0o600,
    root_fd: int | None = None,
    exclusive: bool = False,
) -> int:
    """Open ``rel_path`` under ``root_dir`` (or an already-pinned ``root_fd``) without following symlinks.

    Walks each parent directory relative to a pinned descriptor on the root using
    ``O_DIRECTORY | O_NOFOLLOW`` so neither root replacement nor mid-flight parent
    symlink swaps can escape the confined directory, then opens the leaf with
    ``O_NOFOLLOW | O_NONBLOCK`` and verifies it is a regular file.
    """
    if rel_path.is_absolute() or not rel_path.parts or any(p in ("", ".", "..") for p in rel_path.parts):
        raise PermissionError(f"Refusing non-relative confined write path: {rel_path}")

    step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | (os.O_EXCL if exclusive else os.O_TRUNC)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )

    if root_fd is not None:
        cur_fd = root_fd
        caller_owned_root = True
    else:
        if root_dir is None:
            raise PermissionError("Confined write requires either root_dir or root_fd")
        cur_fd = open_confined_root_fd(root_dir)
        caller_owned_root = False

    try:
        for part in rel_path.parts[:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise PermissionError(f"Cannot create output directory component safely: {exc}") from exc
            try:
                next_fd = os.open(part, step_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise PermissionError(f"Refusing to traverse unsafe output directory component '{part}': {exc}") from exc
            if not (caller_owned_root and cur_fd == root_fd):
                os.close(cur_fd)
            cur_fd = next_fd

        leaf_name = rel_path.parts[-1]
        try:
            leaf_fd = os.open(leaf_name, leaf_flags, mode, dir_fd=cur_fd)
        except FileExistsError:
            if exclusive:
                raise
            raise PermissionError(f"Refusing to overwrite output path safely: {rel_path}")
        except OSError as exc:
            raise PermissionError(f"Refusing to write output path safely: {exc}") from exc
        try:
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError("Output destination is not a regular file")
            return leaf_fd
        except BaseException:
            os.close(leaf_fd)
            raise
    finally:
        if not (caller_owned_root and cur_fd == root_fd):
            os.close(cur_fd)


def unlink_confined_path(root_fd: int, rel_path: Path) -> None:
    """Best-effort unlink of a confined file relative to an open ``root_fd`` without following symlinks."""
    if rel_path.is_absolute() or not rel_path.parts or any(p in ("", ".", "..") for p in rel_path.parts):
        return
    step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = root_fd
    try:
        for part in rel_path.parts[:-1]:
            next_fd = os.open(part, step_flags, dir_fd=cur_fd)
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = next_fd
        os.unlink(rel_path.parts[-1], dir_fd=cur_fd)
    except OSError:
        pass
    finally:
        if cur_fd != root_fd:
            os.close(cur_fd)


def read_confined_bytes(
    root_fd: int,
    rel_path: Path,
    *,
    max_bytes: int = MAX_OUTPUT_FILE_BYTES,
) -> bytes:
    """Read a regular file relative to an open ``root_fd`` without following symlinks."""
    if rel_path.is_absolute() or not rel_path.parts or any(p in ("", ".", "..") for p in rel_path.parts):
        raise PermissionError(f"Refusing non-relative confined read path: {rel_path}")
    step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    cur_fd = root_fd
    try:
        for part in rel_path.parts[:-1]:
            try:
                next_fd = os.open(part, step_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise PermissionError(f"Refusing to traverse unsafe directory component '{part}': {exc}") from exc
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = next_fd
        try:
            leaf_fd = os.open(rel_path.parts[-1], leaf_flags, dir_fd=cur_fd)
        except OSError as exc:
            raise PermissionError(f"Refusing to read output path safely: {exc}") from exc
        try:
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError("Confined read target is not a regular file")
            if st.st_size > max_bytes:
                raise ScalableImageWorkerError(f"Confined read exceeds maximum size ({max_bytes:,} bytes)")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(leaf_fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ScalableImageWorkerError(f"Confined read exceeds maximum size ({max_bytes:,} bytes)")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(leaf_fd)
    finally:
        if cur_fd != root_fd:
            os.close(cur_fd)


async def run_with_dup_fd(fn, root_fd: int, *args, **kwargs):
    """Run ``fn(dup_fd, *args, **kwargs)`` in a worker thread owning a dup'd fd.

    Handles both in-flight cancellation (worker thread closes ``dup_fd`` in its own
    ``finally``) and queued cancellation before execution starts (done-callback closes
    ``dup_fd`` once under a lock so the fd is neither leaked nor double-closed).
    """
    dup_fd = os.dup(root_fd)
    lock = threading.Lock()
    started = False
    closed = False

    def _close_once() -> None:
        nonlocal closed
        with lock:
            if closed:
                return
            closed = True
        os.close(dup_fd)

    def _run():
        nonlocal started
        with lock:
            if closed:
                return None
            started = True
        try:
            return fn(dup_fd, *args, **kwargs)
        finally:
            _close_once()

    def _on_done(_fut) -> None:
        nonlocal closed
        with lock:
            should_close = not started and not closed
            if should_close:
                closed = True
        if should_close:
            os.close(dup_fd)

    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(None, _run)
    except BaseException:
        _close_once()
        raise
    fut.add_done_callback(_on_done)
    return await fut


def _read_regular_file_bounded(path: Path, *, max_bytes: int, label: str) -> bytes:
    """Open ``path`` non-blocking without following symlinks, verify regular file, and cap read size."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ScalableImageWorkerError(f"Worker {label} cannot be opened safely: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ScalableImageWorkerError(f"Worker {label} is not a regular file")
        if st.st_size > max_bytes:
            raise ScalableImageWorkerError(f"Worker {label} exceeds maximum size ({max_bytes:,} bytes)")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ScalableImageWorkerError(f"Worker {label} exceeds maximum size ({max_bytes:,} bytes)")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _copy_regular_file_nofollow(
    src: Path,
    dst: Path,
    *,
    max_bytes: int,
    dst_root: Path | None = None,
    dst_root_fd: int | None = None,
    dst_rel_path: Path | None = None,
) -> None:
    """Copy a regular file from ``src`` to ``dst`` without blocking on FIFOs or following symlinks."""
    src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dst_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        src_fd = os.open(src, src_flags)
    except OSError as exc:
        raise ScalableImageWorkerError(f"Worker output file cannot be opened safely: {exc}") from exc
    try:
        src_st = os.fstat(src_fd)
        if not stat.S_ISREG(src_st.st_mode):
            raise ScalableImageWorkerError("Worker output artifact is not a regular file")
        if src_st.st_size > max_bytes:
            raise ScalableImageWorkerError(f"Worker output exceeds maximum size ({max_bytes:,} bytes)")

        if dst_root_fd is not None:
            if dst_rel_path is None:
                raise PermissionError("Confined copy with dst_root_fd requires dst_rel_path")
            dst_fd = open_confined_write_fd(None, dst_rel_path, mode=0o600, root_fd=dst_root_fd)
        elif dst_root is not None:
            root_resolved = dst_root.resolve()
            try:
                rel_dst = dst.relative_to(root_resolved)
            except ValueError as exc:
                raise PermissionError(f"Output path escapes confined root: {dst}") from exc
            dst_fd = open_confined_write_fd(dst_root, rel_dst, mode=0o600)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                dst_fd = os.open(dst, dst_flags, 0o600)
            except OSError as exc:
                raise PermissionError(f"Refusing to write output path safely: {exc}") from exc
            try:
                dst_st = os.fstat(dst_fd)
                if not stat.S_ISREG(dst_st.st_mode):
                    raise PermissionError("Output destination is not a regular file")
            except BaseException:
                os.close(dst_fd)
                raise
        try:
            total = 0
            while True:
                chunk = os.read(src_fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ScalableImageWorkerError(f"Worker output exceeds maximum size ({max_bytes:,} bytes)")
                view = memoryview(chunk)
                while view:
                    written = os.write(dst_fd, view)
                    view = view[written:]
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)


async def _read_stream_capped(stream: asyncio.StreamReader | None, max_bytes: int) -> bytes:
    """Drain an async pipe while retaining at most ``max_bytes`` (the tail) in memory."""
    if stream is None:
        return b""
    buf = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        if len(chunk) >= max_bytes:
            buf = bytearray(chunk[-max_bytes:])
        else:
            overflow = len(buf) + len(chunk) - max_bytes
            if overflow > 0:
                del buf[:overflow]
            buf.extend(chunk)
    return bytes(buf)


def _select_os_sandbox() -> str:
    """Return ``'bwrap'`` or ``'seatbelt'``, or raise ``ScalableImageSandboxError`` (fail closed)."""
    if sys.platform == "linux":
        if _can_use_bwrap():
            return "bwrap"
        raise ScalableImageSandboxError(
            "Scalable Image rendering requires Bubblewrap (bwrap) on Linux, which is unavailable or restricted.",
            error_type="SandboxError",
        )
    if sys.platform == "darwin":
        seatbelt = Path("/usr/bin/sandbox-exec")
        if seatbelt.is_file() and os.access(seatbelt, os.X_OK):
            return "seatbelt"
        raise ScalableImageSandboxError(
            "Scalable Image rendering requires macOS sandbox-exec, which is unavailable.",
            error_type="SandboxError",
        )
    raise ScalableImageSandboxError(
        f"Scalable Image rendering requires OS-level sandboxing, which is not yet supported on {sys.platform}.",
        error_type="SandboxError",
    )


async def run_scalable_worker(
    request: dict[str, Any],
    *,
    timeout: float = DEFAULT_RENDER_TIMEOUT,
    memory_limit_bytes: int = DEFAULT_WORKER_MEMORY_BYTES,
) -> dict[str, Any]:
    """Execute a render request in an OS-isolated subprocess and return its JSON payload.

    Caller-approved inputs are staged read-only into an isolated ``in/`` directory
    and the worker writes only to a dedicated ``out/`` directory. Filesystem,
    network, memory, and process isolation are enforced outside the Python
    interpreter via Bubblewrap (Linux) or Seatbelt (macOS); unsupported
    environments fail closed.
    """
    sandbox_kind = _select_os_sandbox()
    use_bwrap = sandbox_kind == "bwrap"

    caller_output_path = Path(request["output_path"])
    caller_output_root = Path(request["output_root"]) if request.get("output_root") else None
    caller_root_fd = request.get("output_root_fd")
    caller_rel_path = Path(request["output_rel_path"]) if request.get("output_rel_path") else None
    owned_root_fd: int | None = None
    effective_root_fd: int | None = None
    effective_rel_path: Path | None = None
    if caller_root_fd is not None:
        effective_root_fd = int(caller_root_fd)
        if caller_rel_path is not None:
            effective_rel_path = caller_rel_path
        elif caller_output_root is not None:
            try:
                effective_rel_path = caller_output_path.relative_to(caller_output_root.resolve())
            except ValueError as exc:
                raise PermissionError(f"Output path escapes confined root: {caller_output_path}") from exc
        else:
            raise PermissionError("output_root_fd requires output_rel_path or output_root")
    elif caller_output_root is not None:
        owned_root_fd = open_confined_root_fd(caller_output_root)
        effective_root_fd = owned_root_fd
        try:
            effective_rel_path = caller_output_path.relative_to(caller_output_root.resolve())
        except ValueError as exc:
            os.close(owned_root_fd)
            raise PermissionError(f"Output path escapes confined root: {caller_output_path}") from exc

    out_ext = caller_output_path.suffix.lower() or ".png"
    worker_file = Path(__file__).resolve()

    try:
        with tempfile.TemporaryDirectory(prefix="stimma-scalable-work-") as tmp:
            root_dir = Path(tmp)
            in_dir = root_dir / "in"
            out_dir = root_dir / "out"
            work_dir = root_dir / "work"
            in_dir.mkdir(mode=0o700)
            out_dir.mkdir(mode=0o700)
            work_dir.mkdir(mode=0o700)

            sandbox_in = Path("/sandbox/in") if use_bwrap else in_dir
            sandbox_out = Path("/sandbox/out") if use_bwrap else out_dir
            sandbox_work = Path("/sandbox/work") if use_bwrap else work_dir
            host_out_file = out_dir / f"output{out_ext}"
            sandbox_out_file = sandbox_out / f"output{out_ext}"
            host_resp_path = out_dir / "response.json"
            sandbox_resp_path = sandbox_out / "response.json"
            host_req_path = in_dir / "request.json"
            sandbox_req_path = sandbox_in / "request.json"

            try:
                staged_req = {
                    k: v
                    for k, v in request.items()
                    if k not in ("output_root", "output_root_fd", "output_rel_path")
                }
                worker_request = await asyncio.to_thread(
                    _stage_inputs_readonly,
                    staged_req,
                    in_dir=in_dir,
                    sandbox_in_prefix=sandbox_in,
                    sandbox_out_path=sandbox_out_file,
                )
                host_req_path.write_text(json.dumps(worker_request), encoding="utf-8")
                _make_readonly_tree(in_dir)

                cpu_limit = max(5, int(math.ceil(timeout)) + 5)
                if use_bwrap:
                    bwrap = _bwrap_path()
                    assert bwrap is not None
                    cmd: list[str] = [
                        bwrap,
                        "--unshare-net",
                        "--unshare-ipc",
                        "--unshare-pid",
                        "--unshare-uts",
                        "--die-with-parent",
                        "--new-session",
                        "--proc", "/proc",
                        "--dev", "/dev",
                        "--tmpfs", "/tmp",
                    ]
                    for ro_path in _runtime_ro_binds():
                        cmd += ["--ro-bind", ro_path, ro_path]
                    fonts_env: str | None = None
                    if RENDER_FONTS_DIR.is_dir():
                        cmd += ["--ro-bind", str(RENDER_FONTS_DIR.resolve()), "/sandbox/render_fonts"]
                        fonts_env = "/sandbox/render_fonts"
                    cmd += [
                        "--ro-bind", str(worker_file), "/sandbox/worker/scalable_image_worker.py",
                        "--ro-bind", str(in_dir), "/sandbox/in",
                        "--bind", str(out_dir), "/sandbox/out",
                        "--bind", str(work_dir), "/sandbox/work",
                        "--chdir", "/sandbox/work",
                        sys.executable,
                        "/sandbox/worker/scalable_image_worker.py",
                        str(sandbox_req_path),
                        str(sandbox_resp_path),
                    ]
                    env = _clean_worker_env(
                        str(sandbox_work),
                        fonts_dir=fonts_env,
                        cpu_limit=cpu_limit,
                        memory_limit_bytes=memory_limit_bytes,
                        include_backend_pythonpath=False,
                    )
                else:
                    # macOS Seatbelt
                    profile_text = _macos_seatbelt_profile(
                        in_dir=in_dir,
                        out_dir=out_dir,
                        work_dir=work_dir,
                        worker_file=worker_file,
                        fonts_dir=RENDER_FONTS_DIR if RENDER_FONTS_DIR.is_dir() else None,
                    )
                    cmd = [
                        "/usr/bin/sandbox-exec",
                        "-p",
                        profile_text,
                        sys.executable,
                        str(worker_file),
                        str(sandbox_req_path),
                        str(sandbox_resp_path),
                    ]
                    env = _clean_worker_env(
                        str(work_dir),
                        fonts_dir=str(RENDER_FONTS_DIR.resolve()) if RENDER_FONTS_DIR.is_dir() else None,
                        cpu_limit=cpu_limit,
                        memory_limit_bytes=memory_limit_bytes,
                        include_backend_pythonpath=False,
                    )

                popen_kwargs: dict[str, Any] = {
                    "cwd": str(work_dir),
                    "env": env,
                    "stdout": asyncio.subprocess.DEVNULL,
                    "stderr": asyncio.subprocess.PIPE,
                }
                if os.name == "posix":
                    popen_kwargs["start_new_session"] = True

                proc = await asyncio.create_subprocess_exec(*cmd, **popen_kwargs)

                async def _wait_and_capture() -> bytes:
                    stderr_task = asyncio.create_task(_read_stream_capped(proc.stderr, MAX_STDERR_CAPTURE_BYTES))
                    try:
                        await proc.wait()
                        return await stderr_task
                    except BaseException:
                        stderr_task.cancel()
                        try:
                            await stderr_task
                        except BaseException:
                            pass
                        raise

                try:
                    stderr_bytes = await asyncio.wait_for(_wait_and_capture(), timeout=timeout)
                except asyncio.TimeoutError:
                    _kill_process_group(proc)
                    await proc.wait()
                    raise ScalableImageTimeoutError(
                        f"Drawing program timed out after {timeout:g}s and was terminated.",
                        error_type="TimeoutError",
                    ) from None
                except asyncio.CancelledError:
                    _kill_process_group(proc)
                    try:
                        await proc.wait()
                    except Exception:
                        pass
                    raise
                finally:
                    _kill_process_group(proc)

                if host_resp_path.exists() or host_resp_path.is_symlink():
                    raw_resp = await asyncio.to_thread(
                        _read_regular_file_bounded,
                        host_resp_path,
                        max_bytes=MAX_RESPONSE_JSON_BYTES,
                        label="response",
                    )
                    try:
                        payload = json.loads(raw_resp.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise ScalableImageWorkerError(f"Worker returned unreadable response: {exc}") from exc
                else:
                    stderr_text = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
                    tail = stderr_text[-800:] if stderr_text else f"exit code {proc.returncode}"
                    raise ScalableImageWorkerError(f"Scalable image worker exited unexpectedly: {tail}")

                if not payload.get("ok"):
                    err_type = str(payload.get("error_type") or "WorkerError")
                    msg = str(payload.get("message") or "Drawing program failed")
                    err_file = payload.get("file")
                    err_line = payload.get("line")
                    if err_type == "SandboxError":
                        raise ScalableImageSandboxError(msg, error_type=err_type, file=err_file, line=err_line)
                    if err_type in {"ProgramError", "SyntaxError"}:
                        raise ScalableImageProgramError(msg, error_type=err_type, file=err_file, line=err_line)
                    raise ScalableImageWorkerError(msg, error_type=err_type, file=err_file, line=err_line)

                if not (host_out_file.exists() or host_out_file.is_symlink()):
                    raise ScalableImageWorkerError("Scalable image worker did not produce an output file")
                if effective_root_fd is not None:
                    await run_with_dup_fd(
                        lambda dup_fd: _copy_regular_file_nofollow(
                            host_out_file,
                            caller_output_path,
                            max_bytes=MAX_OUTPUT_FILE_BYTES,
                            dst_root_fd=dup_fd,
                            dst_rel_path=effective_rel_path,
                        ),
                        effective_root_fd,
                    )
                else:
                    await asyncio.to_thread(
                        _copy_regular_file_nofollow,
                        host_out_file,
                        caller_output_path,
                        max_bytes=MAX_OUTPUT_FILE_BYTES,
                        dst_root_fd=None,
                        dst_rel_path=effective_rel_path,
                    )
                payload["output_path"] = str(caller_output_path)
                return payload
            finally:
                _restore_writable_tree(in_dir)
    finally:
        if owned_root_fd is not None:
            os.close(owned_root_fd)


# ---------------------------------------------------------------------------
# Subprocess entry point
# ---------------------------------------------------------------------------


def _disable_networking() -> None:
    def _blocked(*_args, **_kwargs):
        raise PermissionError("Network access is disabled inside drawing programs")

    socket.socket = _blocked  # type: ignore[assignment]
    socket.create_connection = _blocked  # type: ignore[assignment]
    if hasattr(socket, "socketpair"):
        socket.socketpair = _blocked  # type: ignore[assignment]


def _path_is_allowed(candidate: Path, allowed_paths: set[Path], allowed_dirs: list[Path]) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    if resolved in allowed_paths:
        return True
    return any(root == resolved or root in resolved.parents for root in allowed_dirs)


def _install_doodla_fs_guards(dd_mod: Any, allowed_paths: set[Path], allowed_dirs: list[Path]) -> None:
    """Restrict doodla file-loading helpers so program code cannot read arbitrary host files."""
    orig_load_font = getattr(dd_mod, "load_font", None)
    if callable(orig_load_font):
        def _guarded_load_font(source, index: int = 0):
            if not isinstance(source, (bytes, bytearray, memoryview)):
                p = Path(os.fspath(source))
                if not _path_is_allowed(p, allowed_paths, allowed_dirs):
                    raise PermissionError("Direct filesystem font loading is disabled; use bundled/pinned fonts")
            return orig_load_font(source, index=index)

        dd_mod.load_font = _guarded_load_font
        if hasattr(dd_mod, "loadFont"):
            dd_mod.loadFont = _guarded_load_font

    if hasattr(dd_mod, "register_fonts"):
        def _blocked_register_fonts(*_args, **_kwargs):
            raise PermissionError("register_fonts() is disabled inside drawing programs; use bundled/pinned fonts")

        dd_mod.register_fonts = _blocked_register_fonts
        if hasattr(dd_mod, "registerFonts"):
            dd_mod.registerFonts = _blocked_register_fonts

    orig_load_image = getattr(dd_mod, "load_image", None)
    if callable(orig_load_image):
        def _guarded_load_image(source, *args, **kwargs):
            if isinstance(source, (str, os.PathLike)):
                p = Path(os.fspath(source))
                if not _path_is_allowed(p, allowed_paths, allowed_dirs):
                    raise PermissionError(
                        "Direct filesystem image loading is disabled inside drawing programs; "
                        "declare a `dd.Image` prop and pass the image through stimma.draw"
                    )
            return orig_load_image(source, *args, **kwargs)

        dd_mod.load_image = _guarded_load_image
        if hasattr(dd_mod, "loadImage"):
            dd_mod.loadImage = _guarded_load_image

    canvas_cls = getattr(dd_mod, "Canvas", None)
    if canvas_cls is not None:
        orig_canvas_load = getattr(canvas_cls, "load_image", None)
        if callable(orig_canvas_load):
            def _guarded_canvas_load(self, src, *args, **kwargs):
                if isinstance(src, (str, os.PathLike)):
                    p = Path(os.fspath(src))
                    if not _path_is_allowed(p, allowed_paths, allowed_dirs):
                        raise PermissionError(
                            "Direct filesystem image loading is disabled inside drawing programs; "
                            "declare a `dd.Image` prop and pass the image through stimma.draw"
                        )
                return orig_canvas_load(self, src, *args, **kwargs)

            canvas_cls.load_image = _guarded_canvas_load
            if hasattr(canvas_cls, "loadImage"):
                canvas_cls.loadImage = _guarded_canvas_load

        orig_canvas_image = getattr(canvas_cls, "image", None)
        if callable(orig_canvas_image):
            def _guarded_canvas_image(self, img, *args, **kwargs):
                if isinstance(img, (str, os.PathLike)):
                    p = Path(os.fspath(img))
                    if not _path_is_allowed(p, allowed_paths, allowed_dirs):
                        raise PermissionError(
                            "Direct filesystem image loading is disabled inside drawing programs; "
                            "declare a `dd.Image` prop and pass the image through stimma.draw"
                        )
                return orig_canvas_image(self, img, *args, **kwargs)

            canvas_cls.image = _guarded_canvas_image

    layer_cls = getattr(dd_mod, "Layer", None)
    orig_layer_save = getattr(layer_cls, "save", None) if layer_cls is not None else None
    if layer_cls is not None and orig_layer_save is not None:
        def _blocked_layer_save(self, *_args, **_kwargs):
            raise PermissionError("Direct filesystem writes via Layer.save() are disabled inside drawing programs")

        layer_cls.save = _blocked_layer_save

    for fn_name in ("look", "compare"):
        orig_fn = getattr(dd_mod, fn_name, None)
        if callable(orig_fn):
            def _make_guarded_inspect(fn):
                def _wrapped(*args, **kwargs):
                    if kwargs.get("path") is not None:
                        raise PermissionError("Direct filesystem writes are disabled inside drawing programs")
                    return fn(*args, **kwargs)
                return _wrapped

            setattr(dd_mod, fn_name, _make_guarded_inspect(orig_fn))

    import numpy as np

    def _blocked_np_io(*_args, **_kwargs):
        raise PermissionError("Direct filesystem I/O is disabled inside drawing programs")

    for attr in ("load", "loadtxt", "genfromtxt", "fromfile", "save", "savez", "savez_compressed", "savetxt", "memmap"):
        if hasattr(np, attr):
            setattr(np, attr, _blocked_np_io)

    def _restore() -> None:
        if layer_cls is not None and orig_layer_save is not None:
            layer_cls.save = orig_layer_save

    return _restore


def _make_program_import():
    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level != 0:
            raise PermissionError("Relative imports are not allowed inside drawing programs")
        parts = name.split(".")
        root = parts[0]
        if root not in ALLOWED_PROGRAM_MODULES:
            raise PermissionError(
                f"Import '{name}' is not allowed inside drawing programs. "
                f"Allowed modules: {', '.join(sorted(ALLOWED_PROGRAM_MODULES))}"
            )
        if root == "doodla" and any(part.startswith("_") for part in parts[1:]):
            raise PermissionError(f"Private doodla submodule '{name}' cannot be imported directly")
        if root == "doodla" and any(isinstance(item, str) and item.startswith("_") for item in (fromlist or ())):
            raise PermissionError("Private doodla internals cannot be imported directly")
        return py_builtins.__import__(name, globals, locals, fromlist, level)

    return _safe_import


def _blocked_open(*_args, **_kwargs):
    raise PermissionError("Direct filesystem access via open() is disabled inside drawing programs")


def _program_builtins() -> dict[str, Any]:
    return {
        "__import__": _make_program_import(),
        "__build_class__": py_builtins.__build_class__,
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "bytearray": bytearray,
        "bytes": bytes,
        "callable": callable,
        "chr": chr,
        "complex": complex,
        "dict": dict,
        "dir": dir,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "format": format,
        "frozenset": frozenset,
        "getattr": getattr,
        "hasattr": hasattr,
        "hash": hash,
        "hex": hex,
        "id": id,
        "int": int,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "iter": iter,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "next": next,
        "object": object,
        "oct": oct,
        "open": _blocked_open,
        "ord": ord,
        "pow": pow,
        "print": lambda *_a, **_kw: None,
        "range": range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "set": set,
        "setattr": setattr,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "super": super,
        "tuple": tuple,
        "type": type,
        "vars": vars,
        "zip": zip,
        "ArithmeticError": ArithmeticError,
        "AssertionError": AssertionError,
        "AttributeError": AttributeError,
        "Exception": Exception,
        "IndexError": IndexError,
        "KeyError": KeyError,
        "LookupError": LookupError,
        "NameError": NameError,
        "NotImplementedError": NotImplementedError,
        "OverflowError": OverflowError,
        "PermissionError": PermissionError,
        "RecursionError": RecursionError,
        "RuntimeError": RuntimeError,
        "StopIteration": StopIteration,
        "TypeError": TypeError,
        "ValueError": ValueError,
        "ZeroDivisionError": ZeroDivisionError,
    }


def _load_sandboxed_program(source: str, display_name: str, program_name: str | None, dd_mod: Any):
    from doodla.program import Program

    encoded = source.encode("utf-8")
    if len(encoded) > MAX_SOURCE_BYTES:
        raise ValueError(f"Program source exceeds maximum size ({MAX_SOURCE_BYTES} bytes)")

    # Populate linecache so doodla._program_error can show source lines cleanly.
    lines = [line + "\n" for line in source.splitlines()]
    linecache.cache[display_name] = (len(encoded), None, lines, display_name)

    try:
        code = compile(source, display_name, "exec")
    except SyntaxError as exc:
        lineno = exc.lineno
        src_line = lines[lineno - 1].strip() if lineno and 1 <= lineno <= len(lines) else ""
        msg = f"{display_name}:{lineno or 1}: SyntaxError: {exc.msg}"
        if src_line:
            msg += f"\n    {src_line}"
        raise ScalableImageProgramError(msg, error_type="SyntaxError", file=display_name, line=lineno) from None

    namespace: dict[str, Any] = {
        "__builtins__": _program_builtins(),
        "__name__": "_doodla_program_main",
        "__file__": display_name,
    }
    try:
        exec(code, namespace)  # noqa: S102 — isolated worker subprocess with restricted builtins
    except PermissionError as exc:
        raise ScalableImageSandboxError(str(exc), error_type="SandboxError", file=display_name) from None
    except Exception as exc:
        line = None
        for frame in traceback.extract_tb(exc.__traceback__):
            if frame.filename == display_name:
                line = frame.lineno
        src_line = lines[line - 1].strip() if line and 1 <= line <= len(lines) else ""
        loc = f"{display_name}:{line}" if line else display_name
        msg = f"{loc}: {type(exc).__name__}: {exc}"
        if src_line:
            msg += f"\n    {src_line}"
        raise ScalableImageProgramError(msg, error_type="ProgramError", file=display_name, line=line) from None

    found = {k: v for k, v in namespace.items() if isinstance(v, Program)}
    if program_name:
        if program_name not in found:
            raise ValueError(
                f"{display_name} has no program '{program_name}'; "
                f"available: {', '.join(found) or 'none'}"
            )
        prog = found[program_name]
    elif not found:
        raise ValueError(f"{display_name} defines no @dd.program")
    elif len(found) == 1:
        prog = next(iter(found.values()))
    elif "main" in found:
        prog = found["main"]
    else:
        raise ValueError(
            f"{display_name} defines several programs ({', '.join(found)}); "
            f"pick one with {display_name}:<name>"
        )

    prog.file = display_name
    return prog


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    # doodla.Color or numpy scalars
    if hasattr(value, "hex") and callable(value.hex):
        return value.hex()
    if hasattr(value, "item") and callable(value.item):
        return value.item()
    return str(value)


def _save_output_image(
    result: Any,
    output_path: Path,
    *,
    fmt: str,
    bits: int,
    quality: int,
    background: str,
) -> None:
    fmt_lower = fmt.lower()
    if fmt_lower == "png":
        result.save(output_path, bits=bits, dpi=result.dpi)
        return
    if fmt_lower in ("jpeg", "jpg"):
        result.save(output_path, quality=quality, background=background, dpi=result.dpi)
        return
    if fmt_lower == "webp":
        import numpy as np
        from PIL import Image

        arr = np.clip(result.numpy(premultiplied=False) * 255.0 + 0.5, 0, 255).astype(np.uint8)
        img = Image.fromarray(arr, mode="RGBA")
        save_kwargs: dict[str, Any] = {"quality": quality}
        if result.dpi and float(result.dpi) > 0:
            from PIL.TiffImagePlugin import IFDRational

            dpi_rational = IFDRational(int(round(float(result.dpi) * 1000)), 1000)
            exif = Image.Exif()
            exif[282] = dpi_rational  # XResolution
            exif[283] = dpi_rational  # YResolution
            exif[296] = 2  # ResolutionUnit = inches
            save_kwargs["exif"] = exif.tobytes()
        img.save(output_path, format="WEBP", **save_kwargs)
        return
    raise ValueError(f"Unsupported output format '{fmt}'; expected png, jpeg, or webp")


def _classify_annotation(ann: Any, dd_mod: Any) -> tuple[str | None, bool]:
    """Return ``(normalized_doodla_type, is_nullable)`` for a Python type annotation."""
    image_cls = getattr(dd_mod, "Image", None)
    color_cls = getattr(dd_mod, "Color", None)

    def _is_image_type(t: Any) -> bool:
        if image_cls is not None and t is image_cls:
            return True
        return isinstance(t, str) and t.strip().split(".")[-1] == "Image"

    def _is_color_type(t: Any) -> bool:
        if color_cls is not None and t is color_cls:
            return True
        return isinstance(t, str) and t.strip().split(".")[-1] == "Color"

    if ann is inspect.Parameter.empty or ann is None:
        return None, False

    if isinstance(ann, str):
        parts = [p.strip() for p in ann.split("|")]
        nullable = "None" in parts
        non_none = [p for p in parts if p != "None"]
        if len(non_none) == 1:
            inner = non_none[0]
            if inner.startswith(("Optional[", "typing.Optional[")) and inner.endswith("]"):
                nullable = True
                inner = inner[inner.index("[") + 1 : -1].strip()
            if inner.endswith(".Image") or inner == "Image":
                return "image", nullable
            if inner.endswith(".Color") or inner == "Color":
                return "color", nullable
            if any(
                inner.startswith(prefix) and inner.endswith("]")
                for prefix in ("list[", "tuple[", "Sequence[", "typing.List[", "typing.Sequence[")
            ):
                elem = inner[inner.index("[") + 1 : -1].split(",")[0].strip()
                if elem.endswith(".Image") or elem == "Image":
                    return "list[image]", nullable
        return None, nullable

    origin = typing.get_origin(ann)
    args = typing.get_args(ann)

    if origin in (typing.Union, types.UnionType):
        nullable = type(None) in args
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            inner_type, inner_nullable = _classify_annotation(non_none[0], dd_mod)
            return inner_type, nullable or inner_nullable
        return None, nullable

    if _is_image_type(ann):
        return "image", False
    if _is_color_type(ann):
        return "color", False

    if origin in (list, tuple, typing.Sequence, getattr(typing, "Iterable", None)) and args:
        inner_type, _ = _classify_annotation(args[0], dd_mod)
        if inner_type == "image":
            return "list[image]", False

    return None, False


def _normalize_dd_props(prog: Any, dd_mod: Any) -> list[dict[str, Any]]:
    """Normalize nullable image/color annotations that doodla 0.1 classifies as ``any``."""
    raw_props = [dict(entry) for entry in (prog.props() or [])]
    fn = getattr(prog, "fn", None)
    if not callable(fn):
        return raw_props
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return raw_props

    for entry in raw_props:
        name = entry.get("name")
        if not name or name not in sig.parameters:
            continue
        param = sig.parameters[name]
        ann_type, nullable = _classify_annotation(param.annotation, dd_mod)
        if ann_type is not None and entry.get("type") in (None, "any"):
            entry["type"] = ann_type
        if nullable and param.default is None:
            entry["required"] = False
    return raw_props


def _apply_posix_rlimits() -> None:
    if os.name != "posix":
        return
    try:
        import resource
    except ImportError as exc:
        raise ScalableImageSandboxError(
            f"POSIX resource module is unavailable; cannot enforce memory limit: {exc}",
            error_type="SandboxError",
        ) from exc
    cpu_raw = os.environ.get("STIMMA_SCALABLE_CPU_LIMIT")
    if cpu_raw:
        try:
            cpu_sec = max(5, int(cpu_raw))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_sec, cpu_sec))
        except (OSError, ValueError):
            pass
    for limit_name, value in (
        ("RLIMIT_FSIZE", MAX_OUTPUT_FILE_BYTES),
        ("RLIMIT_CORE", 0),
    ):
        lim = getattr(resource, limit_name, None)
        if lim is None:
            continue
        try:
            soft, hard = resource.getrlimit(lim)
            target_hard = value if hard == resource.RLIM_INFINITY else min(hard, value)
            target_soft = min(target_hard, value)
            resource.setrlimit(lim, (target_soft, target_hard))
        except (OSError, ValueError):
            pass
    nofile = getattr(resource, "RLIMIT_NOFILE", None)
    if nofile is not None:
        try:
            soft, hard = resource.getrlimit(nofile)
            cap = 256
            target_hard = cap if hard == resource.RLIM_INFINITY else min(hard, cap)
            target_soft = min(target_hard, cap)
            resource.setrlimit(nofile, (target_soft, target_hard))
        except (OSError, ValueError):
            pass
    mem_raw = os.environ.get("STIMMA_SCALABLE_MEMORY_LIMIT_BYTES")
    if not mem_raw:
        raise ScalableImageSandboxError(
            "Worker memory limit (STIMMA_SCALABLE_MEMORY_LIMIT_BYTES) is not configured.",
            error_type="SandboxError",
        )
    try:
        mem_bytes = int(mem_raw)
    except ValueError as exc:
        raise ScalableImageSandboxError(
            f"Invalid worker memory limit: {exc}",
            error_type="SandboxError",
        ) from exc
    if mem_bytes <= 0:
        raise ScalableImageSandboxError(
            f"Worker memory limit must be positive, got {mem_bytes}.",
            error_type="SandboxError",
        )
    mem_lim_name = "RLIMIT_DATA" if sys.platform == "darwin" else "RLIMIT_AS"
    mem_lim = getattr(resource, mem_lim_name, None)
    if mem_lim is None:
        raise ScalableImageSandboxError(
            f"Platform resource limit {mem_lim_name} is unavailable.",
            error_type="SandboxError",
        )
    try:
        soft, hard = resource.getrlimit(mem_lim)
        target_hard = mem_bytes if hard == resource.RLIM_INFINITY else min(hard, mem_bytes)
        target_soft = min(target_hard, mem_bytes)
        resource.setrlimit(mem_lim, (target_soft, target_hard))
    except (OSError, ValueError) as exc:
        raise ScalableImageSandboxError(
            f"Failed to enforce worker memory limit ({mem_lim_name}): {exc}",
            error_type="SandboxError",
        ) from exc


def _execute_request(request: dict[str, Any]) -> dict[str, Any]:
    _disable_networking()

    import doodla as dd
    from doodla.render import ProgramError, _px, _resolve_density

    # Register Stimma's bundled fonts and any pinned fonts BEFORE installing guards.
    fonts_env = os.environ.get("STIMMA_SCALABLE_FONTS_DIR")
    fonts_dir = Path(fonts_env) if fonts_env else RENDER_FONTS_DIR
    if fonts_dir.is_dir():
        dd.register_fonts(fonts_dir)

    allowed_paths: set[Path] = set()
    allowed_dirs: list[Path] = []
    if fonts_dir.is_dir():
        allowed_dirs.append(fonts_dir.resolve())

    pinned_fonts = request.get("pinned_fonts") or []
    for entry in pinned_fonts:
        font_path = Path(entry["path"])
        if not font_path.is_file():
            raise FileNotFoundError(f"Pinned font file missing: {entry.get('filename') or font_path.name}")
        allowed_paths.add(font_path.resolve())
        dd.load_font(font_path)

    staged_images: dict[str, Any] = request.get("staged_images") or {}
    for val in staged_images.values():
        paths = val if isinstance(val, list) else ([val] if val else [])
        for raw_p in paths:
            p = Path(raw_p)
            if not p.is_file():
                raise FileNotFoundError(f"Staged input image missing: {p.name}")
            allowed_paths.add(p.resolve())

    restore_guards = _install_doodla_fs_guards(dd, allowed_paths, allowed_dirs)

    source = str(request["program_source"])
    display_name = str(request.get("filename") or "program.py")
    program_name = request.get("program_name")
    prog = _load_sandboxed_program(source, display_name, program_name, dd)

    normalized_props = _normalize_dd_props(prog, dd)
    raw_schema_by_name = {entry["name"]: entry for entry in prog.schema}
    schema_by_name = {entry["name"]: entry for entry in normalized_props}

    # Validate image props: never allow un-staged filesystem paths (including defaults).
    user_props = dict(request.get("props") or {})
    for prop_name, entry in schema_by_name.items():
        ptype = entry.get("type")
        raw_ptype = (raw_schema_by_name.get(prop_name) or {}).get("type")
        if ptype in ("image", "list[image]"):
            if prop_name in staged_images:
                raw_staged = staged_images[prop_name]
                if raw_ptype in ("image", "list[image]"):
                    # doodla natively coerces path strings / list[path] for non-union image types.
                    user_props[prop_name] = raw_staged
                elif isinstance(raw_staged, list):
                    # Python 3.10+ unions like `photo: dd.Image | None = None` are reported as
                    # type='any' by doodla 0.1 and do not auto-coerce from path strings.
                    user_props[prop_name] = [dd.load_image(p) for p in raw_staged]
                elif raw_staged is not None:
                    user_props[prop_name] = dd.load_image(raw_staged)
            elif prop_name in user_props and user_props[prop_name] is not None:
                if ptype == "list[image]" and user_props[prop_name] == []:
                    continue
                raise ScalableImageSandboxError(
                    f"Image prop '{prop_name}' must be provided as a media_id, ToolResult, or workspace path.",
                    error_type="SandboxError",
                    file=display_name,
                )
            elif entry.get("default") is not None and entry.get("default") != []:
                raise ScalableImageSandboxError(
                    f"Image prop '{prop_name}' cannot hardcode a filesystem default path; use `= None`.",
                    error_type="SandboxError",
                    file=display_name,
                )
        elif prop_name in staged_images:
            raw_staged = staged_images[prop_name]
            if isinstance(raw_staged, list):
                user_props[prop_name] = [dd.load_image(p) for p in raw_staged]
            elif raw_staged is not None:
                user_props[prop_name] = dd.load_image(raw_staged)

    width = request.get("width")
    height = request.get("height")
    dpi = request.get("dpi")
    density = request.get("density")
    long_edge = request.get("long_edge")
    mode = str(request.get("mode") or "")
    if all(x is None for x in (width, height, dpi, density, long_edge)):
        if mode == "preview":
            long_edge = 768
        elif mode == "render":
            if prog.physical:
                dpi = 150.0
            else:
                long_edge = 1280
    seed = request.get("seed")
    t = request.get("t")
    region = tuple(request["region"]) if request.get("region") is not None else None
    only = request.get("only")
    collect_facts = bool(request.get("facts", True))

    # Pre-check pixel bounds before allocating the canvas.
    fmt = str(request.get("format") or "png")
    format_max_edge = max_edge_for_format(fmt)
    d = _resolve_density(prog, width, height, dpi, density, long_edge)
    if not (d > 0 and math.isfinite(d)):
        raise ValueError(f"Invalid render density: {d}")
    est_w = _px(prog.width * d)
    est_h = _px(prog.height * d)
    if est_w > format_max_edge or est_h > format_max_edge:
        raise ValueError(
            f"Requested render size ({est_w}x{est_h} px) exceeds maximum edge limit ({format_max_edge} px)."
        )
    if est_w * est_h > MAX_OUTPUT_PIXELS:
        raise ValueError(
            f"Requested render size ({est_w}x{est_h} = {est_w * est_h:,} px) "
            f"exceeds maximum pixel limit ({MAX_OUTPUT_PIXELS:,} px)."
        )

    try:
        rendered = dd.render(
            prog,
            props=user_props,
            width=width,
            height=height,
            dpi=dpi,
            density=density,
            long_edge=long_edge,
            seed=seed,
            t=t,
            region=region,
            only=only,
            facts=collect_facts,
        )
    except PermissionError as exc:
        raise ScalableImageSandboxError(str(exc), error_type="SandboxError", file=display_name) from None
    except ProgramError as exc:
        if isinstance(exc.__cause__, PermissionError):
            raise ScalableImageSandboxError(
                str(exc.__cause__), error_type="SandboxError", file=exc.file or display_name, line=exc.line
            ) from None
        raise ScalableImageProgramError(
            str(exc), error_type="ProgramError", file=exc.file or display_name, line=exc.line
        ) from None
    finally:
        restore_guards()

    output_path = Path(request["output_path"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _save_output_image(
        rendered,
        output_path,
        fmt=fmt,
        bits=int(request.get("bits") or 8),
        quality=int(request.get("quality") or 92),
        background=str(request.get("background") or "white"),
    )

    # Summarize resolved props for replay (keep explicit None on nullable image props;
    # non-None image props are persisted via pinned_media instead).
    resolved_summary: dict[str, Any] = {}
    for k, v in rendered.props.items():
        entry = schema_by_name.get(k)
        if entry and entry.get("type") in ("image", "list[image]") and v is not None:
            continue
        resolved_summary[k] = _json_safe(v)

    return {
        "ok": True,
        "output_path": str(output_path),
        "width": int(rendered.width),
        "height": int(rendered.height),
        "dpi": float(rendered.dpi) if rendered.dpi is not None else None,
        "document_width": float(prog.width),
        "document_height": float(prog.height),
        "physical": bool(prog.physical),
        "inch": float(prog.inch),
        "program_name": prog.name,
        "engine": "doodla",
        "engine_version": str(getattr(dd, "__version__", "0.1.0")),
        "seed": int(rendered.props.get("seed", 0)),
        "t": float(rendered.props.get("t", 0.0)),
        "dd_props": normalized_props,
        "resolved_props": resolved_summary,
        "facts": _json_safe(rendered.facts),
        "warnings": list(rendered.warnings),
        "timings": _json_safe(rendered.timings),
    }


def _main() -> int:
    if len(sys.argv) != 3:
        sys.stderr.write("Usage: python -m scalable_image_worker <request.json> <response.json>\n")
        return 2
    req_path = Path(sys.argv[1])
    resp_path = Path(sys.argv[2])
    try:
        _apply_posix_rlimits()
        request = json.loads(req_path.read_text(encoding="utf-8"))
        response = _execute_request(request)
    except ScalableImageWorkerError as exc:
        response = {
            "ok": False,
            "error_type": exc.error_type,
            "message": str(exc),
            "file": exc.file,
            "line": exc.line,
        }
    except Exception as exc:
        response = {
            "ok": False,
            "error_type": type(exc).__name__,
            "message": f"{type(exc).__name__}: {exc}",
            "file": None,
            "line": None,
        }
    resp_path.write_text(json.dumps(response), encoding="utf-8")
    return 0 if response.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
