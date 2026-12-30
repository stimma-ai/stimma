"""Shell commands record what the media files they make were made from.

A command runs with a folder first on its PATH holding, for each media program
on this computer, a stand-in with the same name. The stand-in runs the real
program through ``source_ledger``, so it is recorded however the command gets
there: a loop, a script, ``xargs``. Only installed programs get one, so
``which`` still tells the truth.
"""
from __future__ import annotations

import atexit
import io
import os
import platform
import shlex
import shutil
import sys
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path

from core.logging import get_logger

from .source_ledger import DOWNLOADERS

log = get_logger(__name__)

MEDIA_PROGRAMS = (
    "ffmpeg", "HandBrakeCLI", "MP4Box", "mkvmerge", "mkvextract",
    "magick", "convert", "mogrify", "composite", "montage", "gm", "vips", "vipsthumbnail", "sips",
    "cwebp", "dwebp", "gif2webp", "img2webp", "webpmux", "avifenc", "avifdec", "cjxl", "djxl",
    "heif-convert", "heif-enc", "cjpeg", "djpeg", "jpegtran", "jpegoptim", "optipng", "oxipng", "zopflipng",
    "pngquant", "gifsicle", "gifski", "exiftool", "rembg", "realesrgan-ncnn-vulkan",
    "rsvg-convert", "inkscape", "cairosvg", "potrace", "autotrace", "vtracer",
    "gs", "pdftoppm", "pdftocairo", "mutool",
    "sox", "lame", "flac", "opusenc", "oggenc", "oggdec", "afconvert",
    *DOWNLOADERS,
)

_LEDGER = Path(__file__).with_name("source_ledger.py")
_lock = threading.Lock()
_folder: Path | None = None


def _windows_launcher() -> bytes | None:
    """The launcher Python installs scripts with there. It passes arguments,
    output and exit status through untouched, which a script stand-in can't."""
    import ensurepip
    kind = "t64-arm.exe" if platform.machine().lower() == "arm64" else "t64.exe"
    for wheel in (Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"):
        with zipfile.ZipFile(wheel) as archive:
            return archive.read(f"pip/_vendor/distlib/{kind}")
    return None


def _stand_in(program: str) -> bytes | None:
    if sys.platform != "win32":
        python, ledger, real = (shlex.quote(str(p)) for p in (sys.executable, _LEDGER, program))
        return (f"#!/bin/sh\nif [ -x {python} ] && [ -r {ledger} ]; then\n"
                f"    exec {python} -I -S {ledger} {real} \"$@\"\nfi\nexec {real} \"$@\"\n").encode()
    launcher = _windows_launcher()
    if launcher is None:
        return None
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("__main__.py", (
            "import runpy, sys\n"
            f"sys.argv[:1] = [{str(_LEDGER)!r}, {program!r}]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"))
    return launcher + f'#!"{sys.executable}" -I -S\r\n'.encode() + code.getvalue()


def _find(name: str, path: str | None) -> str | None:
    program = shutil.which(name, path=path)
    if program is None or sys.platform != "win32":
        return program
    # Windows has its own convert.exe, for disks.
    system = os.environ.get("SystemRoot", r"C:\Windows").lower()
    own = name == "convert" and program.lower().startswith(system)
    return program if program.lower().endswith(".exe") and not own else None


def _stand_ins(path: str | None) -> Path:
    """The folder of stand-ins, brought up to date with what is installed."""
    global _folder
    with _lock:
        if _folder is None or not _folder.is_dir():  # Cleaned away as an old temporary folder.
            _folder = Path(tempfile.mkdtemp(prefix="media-programs-"))
            atexit.register(shutil.rmtree, _folder, ignore_errors=True)
        for name in MEDIA_PROGRAMS:
            target = _folder / (f"{name}.exe" if sys.platform == "win32" else name)
            noted = _folder / f".{name}"
            program = _find(name, path)
            if program is None:
                target.unlink(missing_ok=True)
                noted.unlink(missing_ok=True)
                continue
            if target.is_file() and noted.is_file() and noted.read_text(encoding="utf-8") == program:
                continue
            content = _stand_in(program)
            if content is None:
                break
            temp = _folder / f".{name}.new"
            temp.write_bytes(content)
            temp.chmod(0o755)
            os.replace(temp, target)
            noted.write_text(program, encoding="utf-8")
        return _folder


def traced_environment(workspace_dir: Path | str, env: dict[str, str]) -> dict[str, str]:
    """``env`` for one shell command in this workspace. The names added don't
    start with STIMMA_: commands never see Stimma's settings."""
    try:
        path_name = next((name for name in env if name.upper() == "PATH"), "PATH")
        folder = _stand_ins(env.get(path_name))
        return {
            **env,
            path_name: os.pathsep.join(filter(None, (str(folder), env.get(path_name)))),
            "FILE_SOURCES_WORKSPACE": str(Path(workspace_dir).resolve()),
            "FILE_SOURCES_COMMAND": uuid.uuid4().hex,
        }
    except OSError as e:
        log.warning(f"[command-tracing] files made by this command won't record their sources: {e}")
        return env
