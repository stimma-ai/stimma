"""Isolated subprocess worker for rendering Scalable Images (doodla programs).

User/agent drawing programs NEVER execute in the main FastAPI/agent process.
Every preview, library render, and production export spawns a fresh subprocess
with a stripped environment, disabled networking, restricted builtins/imports,
read-only staged inputs, pixel limits, and a hard wall-clock SIGKILL timeout.
"""

from __future__ import annotations

import asyncio
import builtins as py_builtins
import ctypes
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
import struct
import sys
import tempfile
import threading
import traceback
import types
import typing
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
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


def _worker_thread_count() -> int:
    return min(4, max(1, os.cpu_count() or 2))


def _worker_cpu_limit_seconds(timeout: float, worker_threads: int) -> int:
    # POSIX RLIMIT_CPU counts aggregate CPU time across all threads (e.g. Rayon
    # workers), not wall-clock time. Scale the backstop with the worker's thread
    # count so multithreaded renders can run for the full wall-clock timeout
    # without being SIGKILLed early.
    return max(10, int(math.ceil(timeout)) * max(1, worker_threads) + 15)


def _format_worker_exit_reason(returncode: int | None, stderr_text: str = "") -> str:
    if returncode is not None and returncode < 0:
        sig_num = -returncode
        try:
            sig_name = signal.Signals(sig_num).name
        except ValueError:
            sig_name = f"SIG{sig_num}"
        if sig_name in ("SIGKILL", "SIGXCPU"):
            reason = (
                f"killed by signal {sig_num} ({sig_name}; likely exceeded worker memory "
                "or CPU limit — simplify heavy geometry or simulation sources)"
            )
        else:
            reason = f"killed by signal {sig_num} ({sig_name})"
    else:
        reason = f"exit code {returncode}"
    clean_stderr = (stderr_text or "").strip()
    if clean_stderr:
        return f"{reason}; stderr: {clean_stderr[-800:]}"
    return reason


def _clean_worker_env(
    work_dir: str,
    *,
    fonts_dir: str | None,
    cpu_limit: int,
    memory_limit_bytes: int,
    worker_threads: int | None = None,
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
    threads = max(1, int(worker_threads)) if worker_threads is not None else _worker_thread_count()
    env: dict[str, str] = {
        "HOME": work_dir,
        "TMPDIR": work_dir,
        "TEMP": work_dir,
        "TMP": work_dir,
        "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1",
        "RAYON_NUM_THREADS": str(threads),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "STIMMA_SCALABLE_CPU_LIMIT": str(max(1, int(cpu_limit))),
        "STIMMA_SCALABLE_MEMORY_LIMIT_BYTES": str(mem_limit),
    }
    if fonts_dir:
        env["STIMMA_SCALABLE_FONTS_DIR"] = fonts_dir
    for key in (
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTHONNOUSERSITE",
        "PYTHONDONTWRITEBYTECODE",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "LOCALAPPDATA",
    ):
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
    ro_file_mode = 0o444 if os.name == "posix" else stat.S_IREAD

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
        os.chmod(dest, ro_file_mode)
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
        os.chmod(dest, ro_file_mode)
        sanitized_entry = {k: v for k, v in entry.items() if k != "data"}
        sanitized_entry["path"] = str(sandbox_in_prefix / "fonts" / name)
        rewritten_fonts.append(sanitized_entry)
    worker_req["pinned_fonts"] = rewritten_fonts
    return worker_req


def _make_readonly_tree(root: Path) -> None:
    if not root.exists():
        return
    file_mode = 0o444 if os.name == "posix" else stat.S_IREAD
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        for fname in filenames:
            try:
                os.chmod(os.path.join(dirpath, fname), file_mode)
            except OSError:
                pass
        if os.name == "posix":
            try:
                os.chmod(dirpath, 0o555)
            except OSError:
                pass


# Windows FILE_ATTRIBUTE_REPARSE_POINT name-surrogate bit (symlinks, NTFS junctions, mount points).
_REPARSE_TAG_NAME_SURROGATE_BIT = 0x20000000

# Win32 / NT constants for handle-pinned confined filesystem operations on Windows.
_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_FILE_LIST_DIRECTORY = 0x00000001
_WIN_FILE_READ_ATTRIBUTES = 0x00000080
_WIN_FILE_WRITE_ATTRIBUTES = 0x00000100
_WIN_DELETE = 0x00010000
_WIN_SYNCHRONIZE = 0x00100000
_WIN_FILE_GENERIC_READ = 0x00120089
_WIN_FILE_GENERIC_WRITE = 0x00120116
_WIN_FILE_SHARE_READ = 0x00000001
_WIN_FILE_SHARE_WRITE = 0x00000002
_WIN_FILE_SHARE_DELETE = 0x00000004
_WIN_OPEN_EXISTING = 3
_WIN_FILE_ATTRIBUTE_READONLY = 0x00000001
_WIN_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_WIN_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WIN_FILE_TYPE_DISK = 0x0001
_WIN_FILE_BASIC_INFO_CLASS = 0
_WIN_FILE_DISPOSITION_INFO_CLASS = 4
_WIN_FILE_FULL_DIRECTORY_INFO_CLASS = 14
_WIN_FILE_FULL_DIRECTORY_RESTART_INFO_CLASS = 15
_WIN_DUPLICATE_SAME_ACCESS = 0x00000002
_WIN_ERROR_NO_MORE_FILES = 18
_WIN_ERROR_HANDLE_EOF = 38
_NT_OBJ_CASE_INSENSITIVE = 0x00000040
_NT_FILE_OPEN = 1
_NT_FILE_CREATE = 2
_NT_FILE_OPEN_IF = 3
_NT_FILE_DIRECTORY_FILE = 0x00000001
_NT_FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
_NT_FILE_NON_DIRECTORY_FILE = 0x00000040
_NT_FILE_OPEN_FOR_BACKUP_INTENT = 0x00004000
_NT_FILE_OPEN_REPARSE_POINT = 0x00200000


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]


class _FILE_BASIC_INFO(ctypes.Structure):
    _fields_ = [
        ("CreationTime", ctypes.c_int64),
        ("LastAccessTime", ctypes.c_int64),
        ("LastWriteTime", ctypes.c_int64),
        ("ChangeTime", ctypes.c_int64),
        ("FileAttributes", ctypes.c_uint32),
    ]


class _FILE_DISPOSITION_INFO(ctypes.Structure):
    _fields_ = [
        ("DeleteFile", ctypes.c_ubyte),
    ]


class _FILE_FULL_DIR_INFO(ctypes.Structure):
    _fields_ = [
        ("NextEntryOffset", ctypes.c_uint32),
        ("FileIndex", ctypes.c_uint32),
        ("CreationTime", ctypes.c_int64),
        ("LastAccessTime", ctypes.c_int64),
        ("LastWriteTime", ctypes.c_int64),
        ("ChangeTime", ctypes.c_int64),
        ("EndOfFile", ctypes.c_int64),
        ("AllocationSize", ctypes.c_int64),
        ("FileAttributes", ctypes.c_uint32),
        ("FileNameLength", ctypes.c_uint32),
        ("EaSize", ctypes.c_uint32),
        ("FileName", ctypes.c_uint16 * 1),
    ]


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint16),
        ("MaximumLength", ctypes.c_uint16),
        ("Buffer", ctypes.c_void_p),
    ]


class _OBJECT_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint32),
        ("RootDirectory", ctypes.c_void_p),
        ("ObjectName", ctypes.POINTER(_UNICODE_STRING)),
        ("Attributes", ctypes.c_uint32),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [
        ("Status", ctypes.c_void_p),
        ("Information", ctypes.c_size_t),
    ]


@dataclass(frozen=True)
class _Win32HandleInfo:
    attributes: int
    dev: int
    ino: int
    file_type: int


class _RealWin32ConfinedOps:
    """Native Win32/NT handle operations for confined I/O and cleanup on Windows."""

    def __init__(self) -> None:
        import msvcrt

        self._msvcrt = msvcrt
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")

        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p

        kernel32.GetFileInformationByHandle.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
        ]
        kernel32.GetFileInformationByHandle.restype = ctypes.c_int

        kernel32.GetFileInformationByHandleEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.GetFileInformationByHandleEx.restype = ctypes.c_int

        kernel32.GetFileType.argtypes = [ctypes.c_void_p]
        kernel32.GetFileType.restype = ctypes.c_uint32

        kernel32.SetFileInformationByHandle.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.SetFileInformationByHandle.restype = ctypes.c_int

        kernel32.SetEndOfFile.argtypes = [ctypes.c_void_p]
        kernel32.SetEndOfFile.restype = ctypes.c_int

        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p

        kernel32.DuplicateHandle.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_uint32,
        ]
        kernel32.DuplicateHandle.restype = ctypes.c_int

        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        ntdll.NtCreateFile.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_uint32,
            ctypes.POINTER(_OBJECT_ATTRIBUTES),
            ctypes.POINTER(_IO_STATUS_BLOCK),
            ctypes.POINTER(ctypes.c_int64),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        ntdll.NtCreateFile.restype = ctypes.c_int32

        ntdll.RtlNtStatusToDosError.argtypes = [ctypes.c_int32]
        ntdll.RtlNtStatusToDosError.restype = ctypes.c_uint32

        self._k32 = kernel32
        self._ntdll = ntdll

    def open_dir_root(self, path: str, *, desired_access: int, share_mode: int) -> int:
        handle = self._k32.CreateFileW(
            path,
            desired_access,
            share_mode,
            None,
            _WIN_OPEN_EXISTING,
            _WIN_FILE_FLAG_BACKUP_SEMANTICS | _WIN_FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle is None or handle == _WIN_INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(handle)

    def open_relative(
        self,
        parent_handle: int,
        name: str,
        *,
        desired_access: int,
        share_mode: int,
        create_disposition: int,
        create_options: int,
        file_attributes: int = 0,
    ) -> int:
        encoded = name.encode("utf-16-le", errors="surrogatepass")
        byte_len = len(encoded)
        if byte_len > 0xFFFE:
            raise OSError("Path component too long for UNICODE_STRING")
        buf = ctypes.create_string_buffer(encoded + b"\x00\x00")
        ustr = _UNICODE_STRING(
            Length=byte_len,
            MaximumLength=byte_len + 2,
            Buffer=ctypes.addressof(buf),
        )
        obj_attr = _OBJECT_ATTRIBUTES(
            Length=ctypes.sizeof(_OBJECT_ATTRIBUTES),
            RootDirectory=ctypes.c_void_p(parent_handle),
            ObjectName=ctypes.pointer(ustr),
            Attributes=_NT_OBJ_CASE_INSENSITIVE,
            SecurityDescriptor=None,
            SecurityQualityOfService=None,
        )
        iosb = _IO_STATUS_BLOCK()
        out_handle = ctypes.c_void_p()
        status = self._ntdll.NtCreateFile(
            ctypes.byref(out_handle),
            desired_access,
            ctypes.byref(obj_attr),
            ctypes.byref(iosb),
            None,
            file_attributes,
            share_mode,
            create_disposition,
            create_options,
            None,
            0,
        )
        if status < 0:
            dos_err = int(self._ntdll.RtlNtStatusToDosError(status))
            raise ctypes.WinError(dos_err)
        return int(out_handle.value)

    def list_dir_handle(self, dir_handle: int) -> list[str]:
        buf_size = 65536
        buf = ctypes.create_string_buffer(buf_size)
        name_offset = _FILE_FULL_DIR_INFO.FileName.offset
        name_len_offset = _FILE_FULL_DIR_INFO.FileNameLength.offset
        names: list[str] = []
        info_class = _WIN_FILE_FULL_DIRECTORY_RESTART_INFO_CLASS
        while True:
            ok = self._k32.GetFileInformationByHandleEx(
                ctypes.c_void_p(dir_handle),
                info_class,
                buf,
                buf_size,
            )
            info_class = _WIN_FILE_FULL_DIRECTORY_INFO_CLASS
            if not ok:
                err = ctypes.get_last_error()
                if err in (_WIN_ERROR_NO_MORE_FILES, _WIN_ERROR_HANDLE_EOF):
                    break
                raise ctypes.WinError(err)
            raw = buf.raw
            offset = 0
            while True:
                (next_offset,) = struct.unpack_from("<I", raw, offset)
                (name_len,) = struct.unpack_from("<I", raw, offset + name_len_offset)
                name_start = offset + name_offset
                name = raw[name_start : name_start + name_len].decode("utf-16-le", errors="surrogatepass")
                if name not in (".", ".."):
                    names.append(name)
                if next_offset == 0:
                    break
                offset += next_offset
        return names

    def get_handle_info(self, handle: int) -> _Win32HandleInfo:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not self._k32.GetFileInformationByHandle(ctypes.c_void_p(handle), ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        file_type = int(self._k32.GetFileType(ctypes.c_void_p(handle)))
        ino = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        return _Win32HandleInfo(
            attributes=int(info.dwFileAttributes),
            dev=int(info.dwVolumeSerialNumber),
            ino=ino,
            file_type=file_type,
        )

    def set_end_of_file(self, handle: int) -> None:
        if not self._k32.SetEndOfFile(ctypes.c_void_p(handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def clear_readonly(self, handle: int, current_attributes: int) -> None:
        new_attrs = current_attributes & ~_WIN_FILE_ATTRIBUTE_READONLY
        if new_attrs == 0:
            new_attrs = _WIN_FILE_ATTRIBUTE_NORMAL
        basic = _FILE_BASIC_INFO(0, 0, 0, 0, new_attrs)
        if not self._k32.SetFileInformationByHandle(
            ctypes.c_void_p(handle),
            _WIN_FILE_BASIC_INFO_CLASS,
            ctypes.byref(basic),
            ctypes.sizeof(basic),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def mark_delete_on_close(self, handle: int) -> None:
        disp = _FILE_DISPOSITION_INFO(1)
        if not self._k32.SetFileInformationByHandle(
            ctypes.c_void_p(handle),
            _WIN_FILE_DISPOSITION_INFO_CLASS,
            ctypes.byref(disp),
            ctypes.sizeof(disp),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def dup_handle(self, handle: int) -> int:
        proc = self._k32.GetCurrentProcess()
        dup = ctypes.c_void_p()
        if not self._k32.DuplicateHandle(
            proc,
            ctypes.c_void_p(handle),
            proc,
            ctypes.byref(dup),
            0,
            0,
            _WIN_DUPLICATE_SAME_ACCESS,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(dup.value)

    def close_handle(self, handle: int) -> None:
        self._k32.CloseHandle(ctypes.c_void_p(handle))

    def open_osfhandle(self, handle: int, flags: int) -> int:
        return int(self._msvcrt.open_osfhandle(handle, flags))


_WIN32_OPS_SINGLETON: _RealWin32ConfinedOps | None = None


def _get_win32_ops() -> Any | None:
    """Return the native Win32 handle ops backend on Windows, or ``None`` on other OSes."""
    global _WIN32_OPS_SINGLETON
    if os.name != "nt":
        return None
    if _WIN32_OPS_SINGLETON is None:
        _WIN32_OPS_SINGLETON = _RealWin32ConfinedOps()
    return _WIN32_OPS_SINGLETON


def _require_win32_ops() -> Any:
    ops = _get_win32_ops()
    if ops is None:
        raise PermissionError("Windows handle backend is unavailable on this platform")
    return ops


@dataclass(frozen=True)
class _PinnedRootPath:
    """Pinned native Windows directory root for platforms without POSIX ``dir_fd``."""

    path: Path
    dev: int
    ino: int
    win_handle: int


ConfinedRoot = int | _PinnedRootPath


def _supports_dir_fd() -> bool:
    """Return True when the platform supports ``dir_fd`` for open/mkdir/unlink."""
    return (
        os.open in os.supports_dir_fd
        and os.mkdir in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


def _is_link_or_reparse(st: os.stat_result) -> bool:
    """Return True for POSIX symlinks and Windows name-surrogate reparse points (symlinks/junctions)."""
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    return bool(reparse_tag & _REPARSE_TAG_NAME_SURROGATE_BIT)


def _validate_confined_rel_path(rel_path: Path, *, action: str, windows_rules: bool = False) -> None:
    """Reject absolute, rooted, drive-qualified, or traversal components in ``rel_path``.

    On POSIX ``dir_fd`` paths, filenames containing ``:`` or ``\\`` remain valid.
    On Windows (or whenever ``windows_rules`` is True or ``rel_path`` is a
    ``PureWindowsPath``), drive qualifiers, rooted paths, and ``:``/``\\`` within
    components are rejected.
    """
    enforce_win = windows_rules or os.name == "nt" or isinstance(rel_path, PureWindowsPath)
    if (
        rel_path.is_absolute()
        or rel_path.drive
        or rel_path.root
        or rel_path.anchor
        or not rel_path.parts
        or any(
            p in ("", ".", "..") or "/" in p or "\x00" in p or (enforce_win and ("\\" in p or ":" in p))
            for p in rel_path.parts
        )
    ):
        raise PermissionError(f"Refusing non-relative confined {action} path: {rel_path}")
    if enforce_win:
        win_probe = PureWindowsPath(os.fspath(rel_path))
        if win_probe.is_absolute() or win_probe.drive or win_probe.root or win_probe.anchor:
            raise PermissionError(f"Refusing non-relative confined {action} path: {rel_path}")


def _reject_if_symlink(path: Path, *, context: str) -> None:
    """Raise ``PermissionError`` if ``path`` exists and is a symlink or name-surrogate reparse point."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PermissionError(f"{context}: {exc}") from exc
    if _is_link_or_reparse(st):
        raise PermissionError(f"{context}: symlink or reparse point is not allowed")


def _win_open_pinned_dir(
    ops: Any,
    path_str: str,
    *,
    context: str,
    extra_access: int = 0,
) -> _PinnedRootPath:
    """Open a native Windows directory handle with data-level sharing enforcement and non-zero file ID."""
    try:
        # Request FILE_LIST_DIRECTORY (data access) so Windows enforces ShareMode (MS-FSA 2.1.5.1.2)
        # and omitting FILE_SHARE_DELETE blocks concurrent rename/delete while held.
        handle = ops.open_dir_root(
            path_str,
            desired_access=_WIN_FILE_LIST_DIRECTORY | _WIN_FILE_READ_ATTRIBUTES | _WIN_SYNCHRONIZE | extra_access,
            share_mode=_WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
        )
    except OSError as exc:
        raise PermissionError(f"{context}: {exc}") from exc
    try:
        info = ops.get_handle_info(handle)
        if info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError(f"{context}: symlink or reparse point is not allowed")
        if not (info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY):
            raise PermissionError(f"{context}: path is not a real directory")
        if info.ino == 0:
            raise PermissionError(f"{context}: cannot verify directory identity (file ID unavailable)")
        return _PinnedRootPath(path=Path(path_str), dev=info.dev, ino=info.ino, win_handle=handle)
    except BaseException:
        ops.close_handle(handle)
        raise


def _win_verify_pinned_dir(ops: Any, pinned: _PinnedRootPath, *, context: str) -> int:
    """Verify an open pinned Windows directory handle and return its native handle."""
    if pinned.ino == 0:
        raise PermissionError(f"{context}: cannot verify directory identity (file ID unavailable)")
    try:
        info = ops.get_handle_info(pinned.win_handle)
    except OSError as exc:
        raise PermissionError(f"{context}: {exc}") from exc
    if (info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT) or not (info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY):
        raise PermissionError(f"{context}: root is not a real directory")
    if info.ino == 0 or info.dev != pinned.dev or info.ino != pinned.ino:
        raise PermissionError(f"{context}: root directory identity changed")
    return pinned.win_handle


def _win_traverse_parent_dirs(
    ops: Any,
    root: _PinnedRootPath,
    rel_path: Path,
    *,
    create_dirs: bool,
    context: str,
) -> tuple[int, list[int]]:
    """Walk intermediate directories directly relative to ``root.win_handle`` via ``NtCreateFile``."""
    cur_handle = _win_verify_pinned_dir(ops, root, context=context)
    owned_handles: list[int] = []
    disposition = _NT_FILE_OPEN_IF if create_dirs else _NT_FILE_OPEN
    options = (
        _NT_FILE_DIRECTORY_FILE
        | _NT_FILE_OPEN_REPARSE_POINT
        | _NT_FILE_OPEN_FOR_BACKUP_INTENT
        | _NT_FILE_SYNCHRONOUS_IO_NONALERT
    )
    try:
        for part in rel_path.parts[:-1]:
            try:
                child_handle = ops.open_relative(
                    cur_handle,
                    part,
                    desired_access=_WIN_FILE_LIST_DIRECTORY | _WIN_FILE_READ_ATTRIBUTES | _WIN_SYNCHRONIZE,
                    share_mode=_WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
                    create_disposition=disposition,
                    create_options=options,
                    file_attributes=_WIN_FILE_ATTRIBUTE_DIRECTORY,
                )
            except OSError as exc:
                raise PermissionError(f"{context} '{part}': {exc}") from exc
            try:
                info = ops.get_handle_info(child_handle)
                if info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError(f"{context} '{part}': symlink or reparse point is not allowed")
                if not (info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY):
                    raise PermissionError(f"{context} '{part}': not a real directory")
                if info.ino == 0:
                    raise PermissionError(f"{context} '{part}': cannot verify directory identity (file ID unavailable)")
            except BaseException:
                ops.close_handle(child_handle)
                raise
            owned_handles.append(child_handle)
            cur_handle = child_handle
        return cur_handle, owned_handles
    except BaseException:
        for handle in reversed(owned_handles):
            ops.close_handle(handle)
        raise


def _listdir_fd_fresh(dir_fd: int) -> list[str]:
    """List ``dir_fd`` through a fresh open of ``'.'`` relative to ``dir_fd``.

    Opening ``'.'`` relative to an existing directory fd stays pinned to the same
    directory inode while obtaining a fresh directory stream (required on filesystems
    such as Btrfs where an fd opened before child creation otherwise hides new entries).
    """
    fresh_fd = os.open(".", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0), dir_fd=dir_fd)
    try:
        return os.listdir(fresh_fd)
    finally:
        os.close(fresh_fd)


def _restore_writable_tree(root: Path, *, root_handle: ConfinedRoot | None = None) -> None:
    """Restore write permissions on staged input files using verified handles without following links."""
    if root_handle is None:
        try:
            temp_handle = open_confined_root_fd(root)
        except PermissionError:
            return
        try:
            _restore_writable_tree(root, root_handle=temp_handle)
        finally:
            close_confined_root(temp_handle)
        return

    if isinstance(root_handle, int) and not isinstance(root_handle, bool):
        if os.listdir in os.supports_fd and os.stat in os.supports_dir_fd and hasattr(os, "fchmod"):
            step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

            def _walk_fd(dir_fd: int) -> None:
                try:
                    os.fchmod(dir_fd, 0o700)
                except OSError:
                    pass
                try:
                    entries = _listdir_fd_fresh(dir_fd)
                except OSError:
                    return
                for name in entries:
                    try:
                        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        try:
                            child_fd = os.open(name, step_flags, dir_fd=dir_fd)
                        except OSError:
                            continue
                        try:
                            _walk_fd(child_fd)
                        finally:
                            os.close(child_fd)
                    elif stat.S_ISREG(st.st_mode):
                        try:
                            file_fd = os.open(name, file_flags, dir_fd=dir_fd)
                        except OSError:
                            continue
                        try:
                            if stat.S_ISREG(os.fstat(file_fd).st_mode):
                                os.fchmod(file_fd, 0o600)
                        except OSError:
                            pass
                        finally:
                            os.close(file_fd)

            _walk_fd(root_handle)
        return

    ops = _get_win32_ops()
    if ops is None:
        return
    try:
        root_win_handle = _win_verify_pinned_dir(ops, root_handle, context="Cannot restore staging directory")
    except PermissionError:
        return

    child_options = _NT_FILE_OPEN_REPARSE_POINT | _NT_FILE_OPEN_FOR_BACKUP_INTENT | _NT_FILE_SYNCHRONOUS_IO_NONALERT

    def _walk_win(dir_handle: int) -> None:
        try:
            names = ops.list_dir_handle(dir_handle)
        except OSError:
            return
        for name in names:
            if name in ("", ".", "..") or "/" in name or "\\" in name or ":" in name or "\x00" in name:
                continue
            try:
                child_handle = ops.open_relative(
                    dir_handle,
                    name,
                    desired_access=(
                        _WIN_FILE_LIST_DIRECTORY
                        | _WIN_FILE_READ_ATTRIBUTES
                        | _WIN_FILE_WRITE_ATTRIBUTES
                        | _WIN_SYNCHRONIZE
                    ),
                    share_mode=_WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
                    create_disposition=_NT_FILE_OPEN,
                    create_options=child_options,
                )
            except OSError:
                continue
            try:
                info = ops.get_handle_info(child_handle)
                if info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY:
                    if info.ino == 0:
                        continue
                    if info.attributes & _WIN_FILE_ATTRIBUTE_READONLY:
                        try:
                            ops.clear_readonly(child_handle, info.attributes)
                        except OSError:
                            pass
                    _walk_win(child_handle)
                elif info.file_type == _WIN_FILE_TYPE_DISK and (info.attributes & _WIN_FILE_ATTRIBUTE_READONLY):
                    try:
                        ops.clear_readonly(child_handle, info.attributes)
                    except OSError:
                        pass
            except OSError:
                continue
            finally:
                ops.close_handle(child_handle)

    _walk_win(root_win_handle)


def _open_removable_root(root_dir: Path) -> ConfinedRoot:
    """Open a pinned handle to a private temporary directory with delete permission for safe cleanup."""
    if _supports_dir_fd():
        return open_confined_root_fd(root_dir)
    ops = _require_win32_ops()
    normalized = os.path.normpath(os.path.abspath(os.fspath(root_dir)))
    return _win_open_pinned_dir(
        ops,
        normalized,
        context="Cannot pin temporary workspace root safely",
        extra_access=_WIN_DELETE | _WIN_FILE_WRITE_ATTRIBUTES,
    )


def _remove_confined_tree(root_dir: Path, root_handle: ConfinedRoot) -> None:
    """Remove a private temporary directory and its descendants strictly through its pinned handle."""
    if isinstance(root_handle, int) and not isinstance(root_handle, bool):
        orig_id: tuple[int, int] | None = None
        try:
            try:
                orig_st = os.fstat(root_handle)
                orig_id = (int(orig_st.st_dev), int(orig_st.st_ino))
            except OSError:
                orig_id = None
            if (
                os.listdir in os.supports_fd
                and os.stat in os.supports_dir_fd
                and os.unlink in os.supports_dir_fd
                and os.rmdir in os.supports_dir_fd
            ):
                step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

                def _walk_remove_fd(dir_fd: int) -> None:
                    if hasattr(os, "fchmod"):
                        try:
                            os.fchmod(dir_fd, 0o700)
                        except OSError:
                            pass
                    try:
                        entries = _listdir_fd_fresh(dir_fd)
                    except OSError:
                        return
                    for name in entries:
                        try:
                            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            try:
                                child_fd = os.open(name, step_flags, dir_fd=dir_fd)
                            except OSError:
                                continue
                            try:
                                _walk_remove_fd(child_fd)
                            finally:
                                os.close(child_fd)
                            try:
                                os.rmdir(name, dir_fd=dir_fd)
                            except OSError:
                                pass
                        else:
                            try:
                                os.unlink(name, dir_fd=dir_fd)
                            except OSError:
                                pass

                _walk_remove_fd(root_handle)
        finally:
            try:
                os.close(root_handle)
            except OSError:
                pass
        if orig_id is not None:
            try:
                cur_st = os.lstat(root_dir)
                if stat.S_ISDIR(cur_st.st_mode) and (int(cur_st.st_dev), int(cur_st.st_ino)) == orig_id:
                    os.rmdir(root_dir)
            except OSError:
                pass
        return

    ops = _get_win32_ops()
    if ops is None:
        return
    child_options = _NT_FILE_OPEN_REPARSE_POINT | _NT_FILE_OPEN_FOR_BACKUP_INTENT | _NT_FILE_SYNCHRONOUS_IO_NONALERT
    child_access = (
        _WIN_FILE_LIST_DIRECTORY
        | _WIN_FILE_READ_ATTRIBUTES
        | _WIN_FILE_WRITE_ATTRIBUTES
        | _WIN_DELETE
        | _WIN_SYNCHRONIZE
    )
    try:
        try:
            root_win_handle = _win_verify_pinned_dir(ops, root_handle, context="Cannot remove temporary root")
        except PermissionError:
            return

        def _walk_remove_win(dir_handle: int) -> None:
            try:
                names = ops.list_dir_handle(dir_handle)
            except OSError:
                return
            for name in names:
                if name in ("", ".", "..") or "/" in name or "\\" in name or ":" in name or "\x00" in name:
                    continue
                try:
                    child_handle = ops.open_relative(
                        dir_handle,
                        name,
                        desired_access=child_access,
                        share_mode=_WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
                        create_disposition=_NT_FILE_OPEN,
                        create_options=child_options,
                    )
                except OSError:
                    continue
                try:
                    info = ops.get_handle_info(child_handle)
                    if info.attributes & _WIN_FILE_ATTRIBUTE_READONLY:
                        try:
                            ops.clear_readonly(child_handle, info.attributes)
                        except OSError:
                            pass
                    if not (info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT) and (
                        info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY
                    ):
                        if info.ino != 0:
                            _walk_remove_win(child_handle)
                    try:
                        ops.mark_delete_on_close(child_handle)
                    except OSError:
                        pass
                except OSError:
                    continue
                finally:
                    ops.close_handle(child_handle)

        _walk_remove_win(root_win_handle)
        try:
            root_info = ops.get_handle_info(root_win_handle)
            if root_info.attributes & _WIN_FILE_ATTRIBUTE_READONLY:
                ops.clear_readonly(root_win_handle, root_info.attributes)
        except OSError:
            pass
        try:
            ops.mark_delete_on_close(root_win_handle)
        except OSError:
            pass
    finally:
        ops.close_handle(root_handle.win_handle)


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


def close_confined_root(handle: ConfinedRoot | None) -> None:
    """Close a root handle returned by :func:`open_confined_root_fd`."""
    if handle is None:
        return
    if isinstance(handle, int) and not isinstance(handle, bool):
        os.close(handle)
    elif isinstance(handle, _PinnedRootPath):
        ops = _get_win32_ops()
        if ops is not None:
            ops.close_handle(handle.win_handle)


def _dup_confined_root(handle: ConfinedRoot) -> ConfinedRoot:
    """Duplicate a confined root handle for safe cross-thread lifecycle management."""
    if isinstance(handle, int) and not isinstance(handle, bool):
        return os.dup(handle)
    ops = _require_win32_ops()
    return _PinnedRootPath(
        path=handle.path,
        dev=handle.dev,
        ino=handle.ino,
        win_handle=ops.dup_handle(handle.win_handle),
    )


def open_confined_root_fd(root_dir: Path) -> ConfinedRoot:
    """Pin ``root_dir`` without following a symlink or reparse point at the final component.

    On POSIX platforms with ``dir_fd`` support this opens ``root_dir`` with
    ``O_DIRECTORY | O_NOFOLLOW`` and returns a pinned directory file descriptor.
    On Windows this opens a native Win32 directory handle with
    ``FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | SYNCHRONIZE`` (enforcing
    sharing checks) and without ``FILE_SHARE_DELETE`` (blocking rename/delete),
    verifies a non-zero file ID via ``GetFileInformationByHandle``, and fails
    closed if identity cannot be verified.
    """
    normalized = os.path.normpath(os.path.abspath(os.fspath(root_dir)))
    if _supports_dir_fd():
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            return os.open(normalized, flags)
        except OSError as exc:
            raise PermissionError(f"Cannot open output root directory safely: {exc}") from exc

    ops = _get_win32_ops()
    if ops is None:
        raise PermissionError(
            "Cannot open output root directory safely: platform lacks POSIX dir_fd and Windows handle support"
        )
    return _win_open_pinned_dir(ops, normalized, context="Cannot open output root directory safely")


def open_confined_write_fd(
    root_dir: Path | None,
    rel_path: Path,
    *,
    mode: int = 0o600,
    root_fd: ConfinedRoot | None = None,
    exclusive: bool = False,
) -> int:
    """Open ``rel_path`` under ``root_dir`` (or an already-pinned ``root_fd``) without following symlinks.

    On POSIX platforms with ``dir_fd`` support, walks each parent directory relative
    to a pinned descriptor on the root using ``O_DIRECTORY | O_NOFOLLOW`` so neither
    root replacement nor mid-flight parent symlink swaps can escape the confined
    directory, then opens the leaf with ``O_NOFOLLOW | O_NONBLOCK`` and verifies it
    is a regular file. On Windows, anchors every parent and leaf open directly to
    verified directory handles via ``NtCreateFile(RootDirectory=...)`` with
    ``FILE_OPEN_REPARSE_POINT``, verifies the leaf is a regular disk file before
    truncating with ``SetEndOfFile``, and returns a CRT fd.
    """
    windows_rules = (
        isinstance(root_fd, _PinnedRootPath) if root_fd is not None else not _supports_dir_fd()
    )
    _validate_confined_rel_path(rel_path, action="write", windows_rules=windows_rules)

    bin_flag = getattr(os, "O_BINARY", 0)
    step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | (os.O_EXCL if exclusive else os.O_TRUNC)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | bin_flag
    )

    if root_fd is not None:
        root_handle: ConfinedRoot = root_fd
        caller_owned_root = True
    else:
        if root_dir is None:
            raise PermissionError("Confined write requires either root_dir or root_fd")
        root_handle = open_confined_root_fd(root_dir)
        caller_owned_root = False

    if isinstance(root_handle, _PinnedRootPath):
        ops = _require_win32_ops()
        owned_handles: list[int] = []
        try:
            parent_handle, owned_handles = _win_traverse_parent_dirs(
                ops,
                root_handle,
                rel_path,
                create_dirs=True,
                context="Refusing to traverse unsafe output directory component",
            )
            creation = _NT_FILE_CREATE if exclusive else _NT_FILE_OPEN_IF
            try:
                file_handle: int | None = ops.open_relative(
                    parent_handle,
                    rel_path.parts[-1],
                    desired_access=_WIN_FILE_GENERIC_WRITE | _WIN_FILE_READ_ATTRIBUTES,
                    share_mode=_WIN_FILE_SHARE_READ,
                    create_disposition=creation,
                    create_options=(
                        _NT_FILE_NON_DIRECTORY_FILE
                        | _NT_FILE_OPEN_REPARSE_POINT
                        | _NT_FILE_SYNCHRONOUS_IO_NONALERT
                    ),
                    file_attributes=_WIN_FILE_ATTRIBUTE_NORMAL,
                )
            except FileExistsError:
                if exclusive:
                    raise
                raise PermissionError(f"Refusing to overwrite output path safely: {rel_path}")
            except OSError as exc:
                raise PermissionError(f"Refusing to write output path safely: {exc}") from exc
            try:
                info = ops.get_handle_info(file_handle)
                if info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError("Refusing to write output path safely: symlink or reparse point is not allowed")
                if info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY or info.file_type != _WIN_FILE_TYPE_DISK:
                    raise PermissionError("Output destination is not a regular file")
                if not exclusive:
                    ops.set_end_of_file(file_handle)
                leaf_fd = ops.open_osfhandle(file_handle, os.O_WRONLY | bin_flag)
                file_handle = None
                return leaf_fd
            except BaseException:
                if file_handle is not None:
                    ops.close_handle(file_handle)
                raise
        finally:
            for handle in reversed(owned_handles):
                ops.close_handle(handle)
            if not caller_owned_root:
                close_confined_root(root_handle)

    cur_fd = root_handle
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
            if not (caller_owned_root and cur_fd == root_handle):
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
        if not (caller_owned_root and cur_fd == root_handle):
            os.close(cur_fd)


def unlink_confined_path(root_fd: ConfinedRoot, rel_path: Path) -> None:
    """Best-effort unlink of a confined file relative to ``root_fd`` without following symlinks."""
    try:
        _validate_confined_rel_path(rel_path, action="unlink", windows_rules=isinstance(root_fd, _PinnedRootPath))
    except PermissionError:
        return
    if isinstance(root_fd, _PinnedRootPath):
        ops = _get_win32_ops()
        if ops is None:
            return
        try:
            parent_handle, owned_handles = _win_traverse_parent_dirs(
                ops,
                root_fd,
                rel_path,
                create_dirs=False,
                context="Cannot access confined root for unlink",
            )
        except (OSError, PermissionError):
            return
        try:
            try:
                file_handle = ops.open_relative(
                    parent_handle,
                    rel_path.parts[-1],
                    desired_access=_WIN_DELETE | _WIN_FILE_READ_ATTRIBUTES | _WIN_SYNCHRONIZE,
                    share_mode=_WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE | _WIN_FILE_SHARE_DELETE,
                    create_disposition=_NT_FILE_OPEN,
                    create_options=(
                        _NT_FILE_NON_DIRECTORY_FILE
                        | _NT_FILE_OPEN_REPARSE_POINT
                        | _NT_FILE_SYNCHRONOUS_IO_NONALERT
                    ),
                )
            except OSError:
                return
            try:
                info = ops.get_handle_info(file_handle)
                if (info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT) or (
                    info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY
                ):
                    return
                ops.mark_delete_on_close(file_handle)
            except OSError:
                pass
            finally:
                ops.close_handle(file_handle)
        finally:
            for handle in reversed(owned_handles):
                ops.close_handle(handle)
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


def _open_confined_read_fd(
    root_fd: ConfinedRoot,
    rel_path: Path,
    *,
    allow_missing: bool = False,
) -> int | None:
    """Open ``rel_path`` relative to ``root_fd`` for reading without following symlinks/reparse points."""
    _validate_confined_rel_path(rel_path, action="read", windows_rules=isinstance(root_fd, _PinnedRootPath))
    bin_flag = getattr(os, "O_BINARY", 0)
    step_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | bin_flag

    if isinstance(root_fd, _PinnedRootPath):
        ops = _require_win32_ops()
        parent_handle, owned_handles = _win_traverse_parent_dirs(
            ops,
            root_fd,
            rel_path,
            create_dirs=False,
            context="Refusing to traverse unsafe directory component",
        )
        try:
            try:
                file_handle: int | None = ops.open_relative(
                    parent_handle,
                    rel_path.parts[-1],
                    desired_access=_WIN_FILE_GENERIC_READ,
                    share_mode=_WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE | _WIN_FILE_SHARE_DELETE,
                    create_disposition=_NT_FILE_OPEN,
                    create_options=(
                        _NT_FILE_NON_DIRECTORY_FILE
                        | _NT_FILE_OPEN_REPARSE_POINT
                        | _NT_FILE_SYNCHRONOUS_IO_NONALERT
                    ),
                )
            except FileNotFoundError:
                if allow_missing:
                    return None
                raise PermissionError(f"Refusing to read output path safely: {rel_path} not found")
            except OSError as exc:
                raise PermissionError(f"Refusing to read output path safely: {exc}") from exc
            try:
                info = ops.get_handle_info(file_handle)
                if info.attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError("Refusing to read output path safely: symlink or reparse point is not allowed")
                if info.attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY or info.file_type != _WIN_FILE_TYPE_DISK:
                    raise PermissionError("Confined read target is not a regular file")
                leaf_fd = ops.open_osfhandle(file_handle, os.O_RDONLY | bin_flag)
                file_handle = None
                return leaf_fd
            except BaseException:
                if file_handle is not None:
                    ops.close_handle(file_handle)
                raise
        finally:
            for handle in reversed(owned_handles):
                ops.close_handle(handle)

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
            return os.open(rel_path.parts[-1], leaf_flags, dir_fd=cur_fd)
        except FileNotFoundError:
            if allow_missing:
                return None
            raise PermissionError(f"Refusing to read output path safely: {rel_path} not found")
        except OSError as exc:
            raise PermissionError(f"Refusing to read output path safely: {exc}") from exc
    finally:
        if cur_fd != root_fd:
            os.close(cur_fd)


def _read_fd_bounded(
    fd: int,
    *,
    max_bytes: int,
    non_regular_exc: type[Exception],
    non_regular_msg: str,
    size_msg: str,
) -> bytes:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise non_regular_exc(non_regular_msg)
    if st.st_size > max_bytes:
        raise ScalableImageWorkerError(size_msg)
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ScalableImageWorkerError(size_msg)
        chunks.append(chunk)
    return b"".join(chunks)


def read_confined_bytes(
    root_fd: ConfinedRoot,
    rel_path: Path,
    *,
    max_bytes: int = MAX_OUTPUT_FILE_BYTES,
) -> bytes:
    """Read a regular file relative to ``root_fd`` without following symlinks."""
    leaf_fd = _open_confined_read_fd(root_fd, rel_path, allow_missing=False)
    assert leaf_fd is not None
    try:
        return _read_fd_bounded(
            leaf_fd,
            max_bytes=max_bytes,
            non_regular_exc=PermissionError,
            non_regular_msg="Confined read target is not a regular file",
            size_msg=f"Confined read exceeds maximum size ({max_bytes:,} bytes)",
        )
    finally:
        os.close(leaf_fd)


def _read_confined_optional_bytes(
    root_fd: ConfinedRoot,
    rel_path: Path,
    *,
    max_bytes: int,
    label: str,
) -> bytes | None:
    """Read an optional worker artifact relative to pinned ``root_fd``; return ``None`` if absent."""
    try:
        leaf_fd = _open_confined_read_fd(root_fd, rel_path, allow_missing=True)
    except PermissionError as exc:
        raise ScalableImageWorkerError(f"Worker {label} cannot be opened safely: {exc}") from exc
    if leaf_fd is None:
        return None
    try:
        return _read_fd_bounded(
            leaf_fd,
            max_bytes=max_bytes,
            non_regular_exc=ScalableImageWorkerError,
            non_regular_msg=f"Worker {label} is not a regular file",
            size_msg=f"Worker {label} exceeds maximum size ({max_bytes:,} bytes)",
        )
    finally:
        os.close(leaf_fd)


async def _run_with_dup_roots(fn, roots: tuple[ConfinedRoot, ...]):
    """Run ``fn(*duped_roots)`` in a worker thread with safe lifecycle management for pinned handles."""
    duped: list[ConfinedRoot] = []
    try:
        for handle in roots:
            duped.append(_dup_confined_root(handle))
    except BaseException:
        for dup_handle in duped:
            close_confined_root(dup_handle)
        raise

    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    started = False
    closed = False
    finished_flag = False
    finished_event = asyncio.Event()

    def _close_all() -> None:
        for dup_handle in duped:
            close_confined_root(dup_handle)

    def _close_once() -> None:
        nonlocal closed
        with lock:
            if closed:
                return
            closed = True
        _close_all()

    def _run():
        nonlocal started, finished_flag
        with lock:
            if closed:
                finished_flag = True
                return None
            started = True
        try:
            return fn(*duped)
        finally:
            _close_once()
            with lock:
                finished_flag = True
            try:
                loop.call_soon_threadsafe(finished_event.set)
            except RuntimeError:
                pass

    def _on_done(_fut) -> None:
        nonlocal closed
        with lock:
            should_close = not started and not closed
            if should_close:
                closed = True
        if should_close:
            _close_all()

    try:
        fut = loop.run_in_executor(None, _run)
    except BaseException:
        _close_once()
        raise
    fut.add_done_callback(_on_done)
    try:
        return await fut
    except asyncio.CancelledError:
        with lock:
            if not started:
                should_close = not closed
                closed = True
                wait_for_thread = False
            else:
                should_close = False
                wait_for_thread = not finished_flag
        if should_close:
            _close_all()
        if wait_for_thread:
            waiter = asyncio.ensure_future(finished_event.wait())
            while not waiter.done():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    pass
        raise


async def run_with_dup_fd(fn, root_fd: ConfinedRoot, *args, **kwargs):
    """Run ``fn(root_handle, *args, **kwargs)`` in a worker thread safely.

    Duplicates the pinned root handle (POSIX ``os.dup`` or Windows
    ``DuplicateHandle``) for the worker thread and handles both in-flight
    cancellation (waits for the worker thread to finish and close its handles
    before unwinding) and queued cancellation before execution starts
    (closes duplicates immediately under a lock without leaking or double-closing).
    """
    return await _run_with_dup_roots(lambda handle: fn(handle, *args, **kwargs), (root_fd,))


def _read_regular_file_bounded(path: Path, *, max_bytes: int, label: str) -> bytes:
    """Open ``path`` non-blocking without following symlinks, verify regular file, and cap read size."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        try:
            _reject_if_symlink(path, context=f"Worker {label} cannot be opened safely")
        except PermissionError as exc:
            raise ScalableImageWorkerError(str(exc)) from exc
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ScalableImageWorkerError(f"Worker {label} cannot be opened safely: {exc}") from exc
    try:
        return _read_fd_bounded(
            fd,
            max_bytes=max_bytes,
            non_regular_exc=ScalableImageWorkerError,
            non_regular_msg=f"Worker {label} is not a regular file",
            size_msg=f"Worker {label} exceeds maximum size ({max_bytes:,} bytes)",
        )
    finally:
        os.close(fd)


def _copy_regular_file_nofollow(
    src: Path,
    dst: Path,
    *,
    max_bytes: int,
    src_root_fd: ConfinedRoot | None = None,
    src_rel_path: Path | None = None,
    dst_root: Path | None = None,
    dst_root_fd: ConfinedRoot | None = None,
    dst_rel_path: Path | None = None,
) -> None:
    """Copy a regular file from ``src`` to ``dst`` without blocking on FIFOs or following symlinks."""
    bin_flag = getattr(os, "O_BINARY", 0)
    src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | bin_flag
    dst_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | bin_flag
    )
    if src_root_fd is not None:
        if src_rel_path is None:
            raise ScalableImageWorkerError("Confined copy with src_root_fd requires src_rel_path")
        try:
            opened_src = _open_confined_read_fd(src_root_fd, src_rel_path, allow_missing=True)
        except PermissionError as exc:
            raise ScalableImageWorkerError(f"Worker output file cannot be opened safely: {exc}") from exc
        if opened_src is None:
            raise ScalableImageWorkerError("Scalable image worker did not produce an output file")
        src_fd = opened_src
    else:
        if not hasattr(os, "O_NOFOLLOW"):
            try:
                _reject_if_symlink(src, context="Worker output file cannot be opened safely")
            except PermissionError as exc:
                raise ScalableImageWorkerError(str(exc)) from exc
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
            if not hasattr(os, "O_NOFOLLOW"):
                _reject_if_symlink(dst, context="Refusing to write output path safely")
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


async def run_scalable_worker(
    request: dict[str, Any],
    *,
    timeout: float = DEFAULT_RENDER_TIMEOUT,
    memory_limit_bytes: int = DEFAULT_WORKER_MEMORY_BYTES,
) -> dict[str, Any]:
    """Execute a render request in an isolated subprocess and return its JSON payload.

    Caller-approved inputs are staged read-only into a temporary ``in/`` directory
    and the worker writes only to a dedicated ``out/`` directory. The subprocess
    runs with a stripped environment, disabled networking, restricted builtins and
    imports, POSIX resource limits (CPU, memory, file size, file descriptors),
    pixel caps, and a hard wall-clock process-group timeout — working consistently
    across Linux desktop, headless containers, macOS, and Windows with no external
    OS-sandbox dependencies.
    """
    caller_output_path = Path(request["output_path"])
    caller_output_root = Path(request["output_root"]) if request.get("output_root") else None
    caller_root_fd = request.get("output_root_fd")
    caller_rel_path = Path(request["output_rel_path"]) if request.get("output_rel_path") else None
    owned_root_fd: ConfinedRoot | None = None
    effective_root_fd: ConfinedRoot | None = None
    effective_rel_path: Path | None = None
    if caller_root_fd is not None:
        if isinstance(caller_root_fd, _PinnedRootPath):
            effective_root_fd = caller_root_fd
        elif isinstance(caller_root_fd, int) and not isinstance(caller_root_fd, bool):
            effective_root_fd = caller_root_fd
        else:
            raise PermissionError(f"Invalid output_root_fd type: {type(caller_root_fd).__name__}")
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
            close_confined_root(owned_root_fd)
            raise PermissionError(f"Output path escapes confined root: {caller_output_path}") from exc

    out_ext = caller_output_path.suffix.lower() or ".png"
    out_rel_name = Path(f"output{out_ext}")
    worker_file = Path(__file__).resolve()

    tmp = tempfile.mkdtemp(prefix="stimma-scalable-work-")
    tmp_root_fd: ConfinedRoot | None = None
    root_dir = Path(tmp)
    try:
        tmp_root_fd = _open_removable_root(root_dir)
        in_dir = root_dir / "in"
        out_dir = root_dir / "out"
        work_dir = root_dir / "work"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        work_dir.mkdir(mode=0o700)

        in_root_fd: ConfinedRoot | None = None
        out_root_fd: ConfinedRoot | None = None
        host_out_file = out_dir / out_rel_name
        host_resp_path = out_dir / "response.json"
        host_req_path = in_dir / "request.json"

        try:
            in_root_fd = open_confined_root_fd(in_dir)
            out_root_fd = open_confined_root_fd(out_dir)
            staged_req = {
                k: v
                for k, v in request.items()
                if k not in ("output_root", "output_root_fd", "output_rel_path")
            }
            worker_request = await _run_with_dup_roots(
                lambda: _stage_inputs_readonly(
                    staged_req,
                    in_dir=in_dir,
                    sandbox_in_prefix=in_dir,
                    sandbox_out_path=host_out_file,
                ),
                (),
            )
            host_req_path.write_text(json.dumps(worker_request), encoding="utf-8")
            _make_readonly_tree(in_dir)

            worker_threads = _worker_thread_count()
            cpu_limit = _worker_cpu_limit_seconds(timeout, worker_threads)
            cmd = [
                sys.executable,
                str(worker_file),
                str(host_req_path),
                str(host_resp_path),
            ]
            env = _clean_worker_env(
                str(work_dir),
                fonts_dir=str(RENDER_FONTS_DIR.resolve()) if RENDER_FONTS_DIR.is_dir() else None,
                cpu_limit=cpu_limit,
                memory_limit_bytes=memory_limit_bytes,
                worker_threads=worker_threads,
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

            raw_resp = await run_with_dup_fd(
                _read_confined_optional_bytes,
                out_root_fd,
                Path("response.json"),
                max_bytes=MAX_RESPONSE_JSON_BYTES,
                label="response",
            )
            if raw_resp is not None:
                try:
                    payload = json.loads(raw_resp.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise ScalableImageWorkerError(f"Worker returned unreadable response: {exc}") from exc
            else:
                stderr_text = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
                tail = _format_worker_exit_reason(proc.returncode, stderr_text)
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

            if effective_root_fd is not None:
                await _run_with_dup_roots(
                    lambda src_dup, dst_dup: _copy_regular_file_nofollow(
                        host_out_file,
                        caller_output_path,
                        max_bytes=MAX_OUTPUT_FILE_BYTES,
                        src_root_fd=src_dup,
                        src_rel_path=out_rel_name,
                        dst_root_fd=dst_dup,
                        dst_rel_path=effective_rel_path,
                    ),
                    (out_root_fd, effective_root_fd),
                )
            else:
                await run_with_dup_fd(
                    lambda src_dup: _copy_regular_file_nofollow(
                        host_out_file,
                        caller_output_path,
                        max_bytes=MAX_OUTPUT_FILE_BYTES,
                        src_root_fd=src_dup,
                        src_rel_path=out_rel_name,
                        dst_root_fd=None,
                        dst_rel_path=effective_rel_path,
                    ),
                    out_root_fd,
                )
            payload["output_path"] = str(caller_output_path)
            return payload
        finally:
            try:
                close_confined_root(out_root_fd)
            finally:
                if in_root_fd is not None:
                    try:
                        _restore_writable_tree(in_dir, root_handle=in_root_fd)
                    finally:
                        close_confined_root(in_root_fd)
    finally:
        try:
            if tmp_root_fd is not None:
                _remove_confined_tree(root_dir, tmp_root_fd)
            else:
                try:
                    os.rmdir(tmp)
                except OSError:
                    pass
        finally:
            close_confined_root(owned_root_fd)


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
    from print_typography import install_print_wrapping

    install_print_wrapping(dd)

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
    # Print-shop renders reach past the trim by the bleed, given in inches.
    bleed_in = request.get("bleed_in")
    bleed = None
    if bleed_in is not None:
        bleed_in = float(bleed_in)
        if not (0.0 <= bleed_in <= 1.0):
            raise ValueError("bleed_in must be between 0 and 1 inch")
        bleed = bleed_in * float(prog.inch) or None  # document units

    # Pre-check pixel bounds before allocating the canvas.
    fmt = str(request.get("format") or "png")
    format_max_edge = max_edge_for_format(fmt)
    d = _resolve_density(prog, width, height, dpi, density, long_edge)
    if not (d > 0 and math.isfinite(d)):
        raise ValueError(f"Invalid render density: {d}")
    bleed_px = int(math.ceil(bleed * d)) if bleed else 0
    est_w = _px(prog.width * d) + 2 * bleed_px
    est_h = _px(prog.height * d) + 2 * bleed_px
    if est_w > format_max_edge or est_h > format_max_edge:
        raise ValueError(
            f"Requested render size ({est_w}x{est_h} px) exceeds maximum edge limit ({format_max_edge} px)."
        )
    if est_w * est_h > MAX_OUTPUT_PIXELS:
        raise ValueError(
            f"Requested render size ({est_w}x{est_h} = {est_w * est_h:,} px) "
            f"exceeds maximum pixel limit ({MAX_OUTPUT_PIXELS:,} px)."
        )

    times = request.get("times")
    if times is not None:
        reload = lambda: _load_sandboxed_program(source, display_name, program_name, dd)  # noqa: E731
        return _render_frames(dd, ProgramError, prog, reload, request, user_props, display_name, restore_guards,
                              dict(width=width, height=height, dpi=dpi, density=density, long_edge=long_edge,
                                   seed=seed, only=only), est_w, est_h)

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
            **({"bleed": bleed} if bleed else {}),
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
        "trim": [int(v) for v in getattr(rendered, "trim", (0, 0, rendered.width, rendered.height))],
        "bleed": float(getattr(rendered, "bleed", 0.0)),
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


MAX_FRAMES_PER_REQUEST = 240


def _json_copy(v: Any) -> Any:
    """A fresh copy of a plain value (lists and dicts of plain values); anything else as it is."""
    if isinstance(v, list):
        return [_json_copy(x) for x in v]
    if isinstance(v, dict):
        return {k: _json_copy(x) for k, x in v.items()}
    return v


def _render_frames(dd, ProgramError, prog, reload, request, user_props, display_name, restore_guards, size, est_w,
                   est_h):
    """Many frames of one program, at the times in ``request["times"]``, in this one process.

    Each frame is drawn by the program run afresh (``reload``: its source executed in a new namespace, with
    fresh copies of its props), so a frame never sees what drawing another left behind in the program's
    globals: batched, it is the frame drawn alone. The process start and doodla's setup are what is
    shared. The frames are written one after another to the output file as packed straight-alpha RGBA,
    ``width * height * 4`` bytes each.
    """
    times = request["times"]
    if (not isinstance(times, list) or not 1 <= len(times) <= MAX_FRAMES_PER_REQUEST
            or not all(isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) for t in times)):
        raise ValueError(f"times must be a list of 1 to {MAX_FRAMES_PER_REQUEST} finite numbers")
    if est_w * est_h * 4 * len(times) > MAX_OUTPUT_FILE_BYTES:
        raise ScalableImageWorkerError(
            f"{len(times)} frames of {est_w}x{est_h} px are more than one request can return; ask for fewer",
            error_type="TooManyFrames")
    output_path = Path(request["output_path"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame_bytes = est_w * est_h * 4
    count = 0
    try:
        with open(output_path, "wb") as out:
            for n, t in enumerate(times):
                fresh = prog if n == 0 else reload()
                props = {k: _json_copy(v) for k, v in user_props.items()}
                frame = next(iter(dd.render_frames(fresh, [float(t)], props, format="rgba", **size)))
                if len(frame) != frame_bytes:
                    raise ValueError(f"a frame came out {len(frame)} bytes, not {est_w}x{est_h}")
                out.write(frame)
                count += 1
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
    return {"ok": True, "output_path": str(output_path), "width": est_w, "height": est_h, "count": count,
            "frames": "rgba", "engine": "doodla", "engine_version": str(getattr(dd, "__version__", "0.1.0"))}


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
