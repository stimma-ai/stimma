"""Independent workspace copies, sharing filesystem blocks when possible."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile


def try_apfs_clone(source: Path, destination: Path) -> bool:
    """Clone a file or directory to a new path on the same APFS volume."""
    if sys.platform != "darwin":
        return False
    try:
        clonefile = ctypes.CDLL("/usr/lib/libSystem.B.dylib").clonefile
    except (AttributeError, OSError):
        return False
    clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    clonefile.restype = ctypes.c_int
    return clonefile(os.fsencode(source), os.fsencode(destination), 0) == 0


def _try_native_copy(source: Path, destination: Path) -> bool:
    if sys.platform == "darwin":
        return try_apfs_clone(source, destination)
    if sys.platform.startswith("linux"):
        import fcntl

        # FICLONE from linux/fs.h; Python only exports the constant since 3.12.
        with source.open("rb") as src, destination.open("xb") as dst:
            try:
                fcntl.ioctl(dst.fileno(), getattr(fcntl, "FICLONE", 0x40049409), src.fileno())
            except OSError:
                return False
        return True
    if sys.platform == "win32":
        # Windows handles eligible same-volume ReFS copies in its native copy API.
        try:
            copy_file = ctypes.windll.kernel32.CopyFile2
        except AttributeError:
            return False
        copy_file.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p]
        copy_file.restype = ctypes.c_long
        return copy_file(str(source), str(destination), None) == 0
    return False


def workspace_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def copy_workspace_file(
    src: str | os.PathLike, dst: str | os.PathLike, *, preserve_lock_flags: bool = True,
    on_staged: Callable[[Path], None] | None = None,
) -> str:
    """Copy a regular file with copy2 metadata, also usable by shutil.copytree."""
    source = Path(src)
    destination = Path(dst)
    if destination.is_dir():
        destination /= source.name
    if not source.is_file():
        return shutil.copy2(src, dst)
    if destination.exists() and source.samefile(destination):
        raise shutil.SameFileError(f"{source!s} and {destination!s} are the same file")

    # clonefile requires a fresh pathname. Publish only a complete copy, even
    # when refreshing an existing attachment or falling back after a clone error.
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        staged = Path(scratch) / "file"
        # BSD immutable and append-only flags prevent rename, even by the owner.
        blocking_flags = stat.UF_IMMUTABLE | stat.UF_APPEND | stat.SF_IMMUTABLE | stat.SF_APPEND
        if _try_native_copy(source.resolve(strict=True), staged):
            flags = staged.stat().st_flags if hasattr(os, "chflags") else 0
            if flags & blocking_flags:
                os.chflags(staged, flags & ~blocking_flags)
            shutil.copystat(source, staged)
        else:
            shutil.copy2(source, staged)
        flags = staged.stat().st_flags if hasattr(os, "chflags") else 0
        if flags & blocking_flags:
            os.chflags(staged, flags & ~blocking_flags)
        if on_staged:
            on_staged(staged)
        os.replace(staged, destination)
        if preserve_lock_flags and flags & blocking_flags:
            os.chflags(destination, flags)
    return str(destination)
