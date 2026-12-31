"""Sandboxed Python runtime and injected Stimma SDK for agent v2."""

from __future__ import annotations

import asyncio
import importlib as _importlib
import builtins as py_builtins
import hashlib
import io
import json
import math
import os
import random
import statistics
import time
import re
import traceback
import threading
import base64 as _base64_mod
import collections
import colorsys
import copy
import csv
import dataclasses as _dataclasses_mod
import datetime
import fnmatch
import functools
import glob as _glob_mod
import hashlib
import io as _io_mod
import itertools
import pathlib
import statistics
import shutil as _shutil_mod
import string
import struct
import textwrap
import urllib
import urllib.parse
import urllib.request
import zipfile as _zipfile_mod

import aiohttp
from collections import Counter, defaultdict, deque
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from weakref import WeakKeyDictionary
from dataclasses import dataclass, field
from itertools import chain, combinations, count, cycle, islice, permutations, product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Sequence

import numpy
import PIL
import PIL.Image
import PIL.ImageDraw
import PIL.ImageEnhance
import PIL.ImageFilter
import PIL.ImageFont
import PIL.ImageOps
from PIL import Image
from utils.image_ops import png_compatible
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


# Only on hosts without per-thread working directories (e.g. Windows).
# Keep the shared directory stable across awaits. Runs in
# the same workspace share it: a chat's background run_code must not block the
# agent's next run_code in that chat for as long as its generations take.
_code_cwd_states = WeakKeyDictionary()
_code_cwd_owner: ContextVar[dict | None] = ContextVar("code_cwd_owner", default=None)
# Held while the directory changes hands, and while a run's thread wakes up:
# the thread must never go on with its code while another run is taking it.
_cwd_handover = threading.Lock()


class CodeRunStopped(Exception):
    """A run was stopped while it waited for the working directory."""


def _cwd_state() -> dict:
    loop = asyncio.get_running_loop()
    state = _code_cwd_states.get(loop)
    if state is None:
        state = {"cond": asyncio.Condition(), "workspace": None, "previous": None, "leases": []}
        _code_cwd_states[loop] = state
    return state


def _may_take(state: dict, workspace: Path) -> bool:
    """Whether a run in ``workspace`` may have the working directory now.

    It's free, or already there; or every run holding it lends it out: it is
    waiting for the user to answer a card, or none of its code is running
    (all of it is waiting, for generations as a rule).
    """
    if state["workspace"] in (None, workspace):
        return True
    return bool(state["leases"]) and all(
        (lease["lent"] > 0 and not lease["calls"] and lease["users"] == {None}) or
        (not lease["users"] and lease["calls"] == lease["parked"] + lease["lent"])
        for lease in state["leases"])


async def _take_cwd(state: dict, lease: dict, *, should_stop=None, on_wait=None) -> None:
    cond = state["cond"]
    workspace = lease["workspace"]
    async with cond:
        waited = False
        try:
            while True:
                with _cwd_handover:
                    if _may_take(state, workspace):
                        _hand_over(state, lease)
                        return
                if should_stop is not None and should_stop():
                    raise CodeRunStopped()
                # A synchronous loop never sleeps in the selector. Ask for
                # a turn at its next safe point. Give a newly admitted run
                # time to work before asking it to yield the directory back.
                if time.monotonic() - state["since"] >= 0.25:
                    for other in state["leases"]:
                        if other["users"]:
                            other["yield_requested"] = True
                if not waited:
                    waited = True
                    if on_wait is not None:
                        on_wait(True)
                try:
                    await asyncio.wait_for(cond.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
        finally:
            if waited and on_wait is not None:
                on_wait(False)


def _hand_over(state: dict, lease: dict) -> None:
    workspace = lease["workspace"]
    if lease["held"]:
        return  # another branch of the run took it back meanwhile
    if state["workspace"] != workspace:
        # A missing or inaccessible target must leave the current holders
        # intact. Clearing them first would strand every other workspace.
        previous = Path.cwd() if state["workspace"] is None else state["previous"]
        os.chdir(workspace)
        state["previous"] = previous
        for other in state["leases"]:
            other["held"] = False
        state["leases"] = []
        state["workspace"] = workspace
        state["since"] = time.monotonic()
        state["cond"].notify_all()
    state["leases"].append(lease)
    lease["held"] = True
    lease["yield_requested"] = False


async def _give_back_cwd(state: dict, lease: dict) -> None:
    async with state["cond"]:
        if not lease["held"]:
            return  # lent out and never taken back (the run ended while it waited)
        lease["held"] = False
        state["leases"].remove(lease)
        if not state["leases"]:
            os.chdir(state["previous"])
            state["workspace"] = None
            state["previous"] = None
        state["cond"].notify_all()


@asynccontextmanager
async def _code_workspace(workspace: Path, *, should_stop=None, on_wait=None):
    """Hold the process working directory at ``workspace`` for a code run.

    While another workspace holds it, the run waits; ``should_stop`` is
    checked as it waits so a canceled or interrupted run ends there
    (raising ``CodeRunStopped``), and ``on_wait(waiting)`` is told when the
    wait starts and ends so the run can say why nothing is happening. A run
    waiting for the user to answer a card lends it out
    (:func:`lend_working_directory`).
    """
    workspace = workspace.resolve()
    owner = _code_cwd_owner.get()
    if owner is not None and owner["active"]:
        if owner["workspace"] != workspace:
            raise RuntimeError("Nested code execution must use the same workspace")
        yield
        return
    state = _cwd_state()
    lease = {
        "workspace": workspace, "active": True, "held": False, "lent": 0,
        # None is the worker itself. Each active helper uses its thread id.
        # The directory can move only when all users and SDK calls are parked.
        "calls": 0, "parked": 0, "users": {None},
    }
    await _take_cwd(state, lease, should_stop=should_stop, on_wait=on_wait)
    token = _code_cwd_owner.set(lease)
    try:
        yield
    finally:
        lease["active"] = False
        _code_cwd_owner.reset(token)
        # Shielded so a cancelled run still restores cwd.
        await asyncio.shield(_give_back_cwd(state, lease))


@asynccontextmanager
async def lend_working_directory():
    """While this run's code waits for the user (a permission card), other chats' code may use the working directory.

    An unanswered card would otherwise hold every other workspace's code
    for as long as it stays open. Once every run holding the directory is
    waiting like this, a run in another workspace takes it; after the answer
    this run takes it back (waiting for that code like any other) before
    its code goes on. For a card inside an SDK call the worker and any
    parallel branches must also be parked before the directory can move.
    """
    lease = _code_cwd_owner.get()
    state = _code_cwd_states.get(asyncio.get_running_loop())
    if lease is None or not lease["active"] or state is None:
        yield
        return
    lease["lent"] += 1
    async with state["cond"]:
        state["cond"].notify_all()
    unwinding = False
    try:
        yield
    except asyncio.CancelledError:
        unwinding = True
        raise
    finally:
        lease["lent"] -= 1
        if not unwinding and lease["active"] and not lease["held"]:
            await _take_cwd(state, lease)


@asynccontextmanager
async def sdk_call_under_way():
    """Count an SDK call this run's code made: until it is parked, its workspace stays where it is."""
    lease = _code_cwd_owner.get()
    if lease is None:
        yield
        return
    lease["calls"] += 1
    try:
        yield
    finally:
        lease["calls"] -= 1


@asynccontextmanager
async def park_for_generation():
    """While this SDK call waits for a generation, other chats' code may use the working directory.

    A video clip can take minutes. The directory only moves once all of this
    run's code is waiting, and is back before any of it goes on.
    """
    lease = _code_cwd_owner.get()
    state = _code_cwd_states.get(asyncio.get_running_loop())
    if lease is None or not lease["active"] or state is None:
        yield
        return
    lease["parked"] += 1
    unwinding = False
    try:
        yield
    except asyncio.CancelledError:
        unwinding = True
        raise
    finally:
        lease["parked"] -= 1
        if not unwinding and lease["active"] and not lease["held"]:
            await _take_cwd(state, lease)


class _CwdLender:
    """Tells the working directory's holders when a run's thread has nothing to do, and has it back before it goes on."""

    def __init__(self, state: dict, lease: dict, loop):
        self._state, self._lease, self._loop = state, lease, loop

    @property
    def requested(self) -> bool:
        return self._lease["yield_requested"]

    def give_turn(self, helper):
        """Park one thread between iterations until it has its own cwd again."""
        if helper in self._lease["users"]:
            asyncio.run_coroutine_threadsafe(self._offer(helper), self._loop).result()

    async def _offer(self, helper):
        lease, state = self._lease, self._state
        cond = state["cond"]
        async with cond:
            if not lease["held"] or lease["calls"] != lease["parked"] + lease["lent"]:
                lease["yield_requested"] = False
                return
            # Leave the request visible to the other threads until they
            # reach their own checkpoints. Never park a native call for them.
            self.asleep(helper)
            cond.notify_all()
            try:
                # Give staggered helpers one full workspace polling interval
                # to finish their current calls. Bound the pause if another
                # thread needs this one to make progress.
                await asyncio.wait_for(cond.wait_for(lambda: not lease["held"]), timeout=0.5)
            except asyncio.TimeoutError:
                pass
            finally:
                lease["yield_requested"] = False
                lease["users"].add(helper)
        if not lease["held"]:
            # Even a cancelled worker may run finally blocks that write files.
            await _take_cwd(state, lease)

    def asleep(self, helper=None) -> None:
        self._lease["users"].discard(helper)

    def awake(self, helper=None) -> None:
        lease = self._lease
        with _cwd_handover:
            lease["users"].add(helper)
            if lease["held"] or not lease["active"]:
                return
        # Only the initial wait is interruptible. A worker that already
        # started can write relative paths while unwinding a cancellation.
        asyncio.run_coroutine_threadsafe(_take_cwd(self._state, lease), self._loop).result()


def _disabled_image_show(self, *args, **kwargs):
    raise RuntimeError(
        "Image.show() opens a desktop image viewer on the user's machine and is disabled. "
        "Use stimma.show(path_or_media_id, role='final' or 'intermediate') to display images to the user in chat."
    )


# Agent-written code calls PIL's Image.show() constantly; on the backend host
# that spawns a native Preview/viewer window per image, stealing focus on the
# user's machine. Disable it process-wide (nothing in the backend uses it) and
# point the model at the product path.
PIL.Image.Image.show = _disabled_image_show

from config import get_settings
from core.profile_context import get_current_profile
from database import MediaItem
from llm_resolver import get_effective_llm_config

from core.logging import get_logger

from project_service import infer_project_id_from_workspace_path
from .code_lint import lint_code, format_lint_errors
from .tools.call_tool import execute_call_tool, _json_safe_pathlikes
from .tools.library import get_media_for_workspace, save_workspace_file
from .tools.show import show as show_tool

log = get_logger(__name__)

def _sandbox_json_default(value: Any) -> Any:
    """What run_code's json does with values plain json rejects: SDK results
    (ToolResult and its Path), paths, sets and numpy values, so an agent can
    json.dump its own results without converting them first."""
    if isinstance(value, os.PathLike):
        return os.fsdecode(os.fspath(value))
    if _dataclasses_mod.is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in _dataclasses_mod.fields(value)}
    if isinstance(value, (set, frozenset)):
        return list(value)
    if isinstance(value, numpy.generic):
        return value.item()
    if isinstance(value, numpy.ndarray):
        return value.tolist()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _make_sandbox_json():
    import types

    module = types.ModuleType("json", json.__doc__)
    module.__dict__.update({k: v for k, v in vars(json).items() if not k.startswith("__")})

    def _default(user_default):
        if user_default is None:
            return _sandbox_json_default

        def chained(value):
            try:
                return user_default(value)
            except TypeError:
                return _sandbox_json_default(value)
        return chained

    def dumps(obj, *args, default=None, **kwargs):
        return json.dumps(obj, *args, default=_default(default), **kwargs)

    def dump(obj, fp, *args, default=None, **kwargs):
        return json.dump(obj, fp, *args, default=_default(default), **kwargs)

    module.dumps, module.dump = dumps, dump
    return module


_SANDBOX_JSON = _make_sandbox_json()


ALLOWED_MODULES: dict[str, Any] = {
    "asyncio": asyncio,
    "base64": _base64_mod,
    "collections": collections,
    "colorsys": colorsys,
    "copy": copy,
    "csv": csv,
    "dataclasses": _dataclasses_mod,
    "datetime": datetime,
    "fnmatch": fnmatch,
    "functools": functools,
    "hashlib": hashlib,
    "io": _io_mod,
    "itertools": itertools,
    "json": _SANDBOX_JSON,
    "math": math,
    "numpy": numpy,
    "os.path": os.path,
    "pathlib": pathlib,
    "PIL": PIL,
    "random": random,
    "re": re,
    "statistics": statistics,
    "string": string,
    "struct": struct,
    "textwrap": textwrap,
    "urllib": urllib,
    "urllib.parse": urllib.parse,
    "urllib.request": urllib.request,
    "zipfile": _zipfile_mod,
    "aiohttp": aiohttp,
}


# Agent code gets NumPy whose arrays remember the images they were made from.
from .source_tags import sandbox_numpy as _sandbox_numpy  # noqa: E402

_SANDBOX_NUMPY = _sandbox_numpy()
ALLOWED_MODULES["numpy"] = _SANDBOX_NUMPY


# Human-readable list of the sandbox's allow-list, for embedding in agent
# prompts. Keep in sync with ``ALLOWED_MODULES`` above — both the main
# agent's ``run_code`` description and the flow agent's ``code()`` /
# ``create_image()`` docs reference this so the model has a single source
# of truth for what it can import in sandboxed Python.
ALLOWED_MODULES_PROMPT_DESCRIPTION = (
    "Allowed imports: asyncio, base64, collections, colorsys, copy, csv, "
    "dataclasses, datetime, time (no sleep: use asyncio.sleep), fnmatch, functools, glob (workspace-scoped: glob, "
    "iglob, escape), hashlib, io, itertools, json, math, numpy, "
    "os (workspace-scoped: getcwd, listdir, walk, makedirs, mkdir, remove, "
    "rename, stat + full os.path), pathlib, PIL (all submodules: Image, "
    "ImageDraw, ImageFilter, ImageFont, ImageOps, ImageEnhance), random, re, "
    "shutil (workspace-scoped: copy, copyfile, copy2), statistics, string, struct, textwrap, urllib / urllib.parse / "
    "urllib.request, zipfile, aiohttp. "
    "tqdm is also importable (sandbox-patched for progress display). "
    "For video/audio processing (concat, trim, remux, probe) use "
    "`await stimma.ffmpeg(...)` / `await stimma.ffprobe(...)` — workspace-jailed, "
    "no subprocess import needed."
)


class _SafeTime:
    """``time`` for run_code: everything except a blocking ``sleep``.

    A blocking sleep keeps the worker from handling Stop and can hold a
    shared working directory. The module must still be importable: datetime's C
    implementation imports ``time`` (strftime, timetuple, now) and
    ``_strptime`` through the *calling frame's* ``__import__``, which is the
    sandbox's, so denying it broke ordinary datetime use.
    """

    def __getattr__(self, name: str):
        if name == "sleep":
            raise AttributeError(
                "time.sleep blocks the worker. Use `await asyncio.sleep(seconds)` in run_code."
            )
        return getattr(time, name)


_SAFE_TIME = _SafeTime()


def _import_denied_message(name: str) -> str:
    """Denial message that also says what *is* importable.

    The allow-list is in the run_code tool description too, but a denial is the
    moment the boundary actually matters — repeating it here turns a dead end
    into a correction the model can act on without another round trip.
    """
    if name == "doodla" or name.startswith("doodla."):
        return (
            f"Import '{name}' is not allowed in run_code. "
            "Write a workspace .py file with @dd.program using write_file, then run it "
            "with await stimma.draw.preview('file.py') or await stimma.draw.render('file.py')."
        )
    return (
        f"Import '{name}' is not allowed in run_code. "
        f"{ALLOWED_MODULES_PROMPT_DESCRIPTION}"
    )


def _make_workspace_resolver(workspace_dir: Path, project_workspace_dir: Path | None = None, *, read_only: bool = False):
    """Resolve a path against the workspace and enforce the workspace jail.

    Shared by the sandbox's ``open()`` and ``os`` surfaces so filesystem
    access has exactly one containment rule.
    """
    workspace_root = workspace_dir.resolve()
    project_workspace_root = project_workspace_dir.resolve() if project_workspace_dir else None
    from .tools._workspace_files import skill_resource_roots
    resource_roots = skill_resource_roots() if read_only else {}

    def _resolve(file: str | os.PathLike[str]) -> Path:
        candidate = Path(file)
        if not candidate.is_absolute():
            candidate = workspace_root / candidate
        relative = candidate.relative_to(workspace_root) if candidate.is_relative_to(workspace_root) else None
        if relative is not None and relative.parts[:2] == (".stimma", "skills"):
            if not read_only:
                raise PermissionError("Skill resources are read-only")
            if len(relative.parts) >= 3 and relative.parts[2] in resource_roots:
                from .tools._workspace_files import resolve_workspace_path
                resolved, error = resolve_workspace_path(str(workspace_root), relative.as_posix())
                if error:
                    raise PermissionError(error)
                return resolved
        resolved = candidate.resolve()
        allowed_roots = [workspace_root, *resource_roots.values()]
        if project_workspace_root is not None:
            allowed_roots.append(project_workspace_root)
        if not any(root == resolved or root in resolved.parents for root in allowed_roots):
            raise PermissionError(
                "run_code filesystem access is restricted to the chat workspace "
                "and shared project workspace"
            )
        return resolved

    return _resolve


class _SafeOS:
    """Workspace-jailed ``os`` for run_code.

    The sandbox historically exposed ``os`` as a bare ``path``-only namespace;
    every other attribute failed with an unexplained AttributeError, which
    reads as a bug rather than a boundary and costs the agent a round-trip per
    discovery. This provides the common filesystem operations (contained to
    the workspace, same rule as the sandbox ``open()``) and names the boundary
    explicitly for everything else.
    """

    def __init__(self, workspace_dir: Path, project_workspace_dir: Path | None = None):
        self._resolve = _make_workspace_resolver(workspace_dir, project_workspace_dir)
        self._read_resolve = _make_workspace_resolver(workspace_dir, project_workspace_dir, read_only=True)
        self._workspace_root = workspace_dir.resolve()
        self.path = os.path
        self.sep = os.sep
        self.linesep = os.linesep

    def getcwd(self) -> str:
        return str(self._workspace_root)

    def listdir(self, path: str | os.PathLike[str] = ".") -> list[str]:
        return os.listdir(self._read_resolve(path))

    def walk(self, top: str | os.PathLike[str] = ".", **kwargs):
        # followlinks stays False (the default) so a symlink can't walk out
        # of the jail.
        kwargs.pop("followlinks", None)
        return os.walk(self._read_resolve(top), **kwargs)

    def stat(self, path: str | os.PathLike[str]):
        return os.stat(self._read_resolve(path))

    def makedirs(self, path: str | os.PathLike[str], exist_ok: bool = False) -> None:
        os.makedirs(self._resolve(path), exist_ok=exist_ok)

    def mkdir(self, path: str | os.PathLike[str]) -> None:
        os.mkdir(self._resolve(path))

    def remove(self, path: str | os.PathLike[str]) -> None:
        os.remove(self._resolve(path))

    def unlink(self, path: str | os.PathLike[str]) -> None:
        os.unlink(self._resolve(path))

    def rmdir(self, path: str | os.PathLike[str]) -> None:
        os.rmdir(self._resolve(path))

    def rename(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        os.rename(self._resolve(src), self._resolve(dst))

    def replace(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        os.replace(self._resolve(src), self._resolve(dst))

    def __getattr__(self, name: str):
        raise AttributeError(
            f"os.{name} is not available in run_code. Available (workspace-scoped): "
            "getcwd, listdir, walk, stat, makedirs, mkdir, remove, unlink, rmdir, "
            "rename, replace, and all of os.path. Use pathlib for anything else."
        )


class _SafeGlob:
    """Workspace-jailed ``glob`` for run_code.

    Wildcards can't match ``.`` / ``..`` directory entries (scandir never
    yields them), so containment only has to check the pattern string itself
    — literal ``..`` or absolute escapes resolve outside the jail and raise,
    same rule as the sandbox ``open()`` and ``os``. Relative patterns match
    against the workspace root and return relative paths, matching stdlib
    glob semantics with the workspace as cwd.
    """

    def __init__(self, workspace_dir: Path, project_workspace_dir: Path | None = None):
        self._resolve = _make_workspace_resolver(workspace_dir, project_workspace_dir, read_only=True)
        self._workspace_root = workspace_dir.resolve()
        self.escape = _glob_mod.escape

    def glob(self, pathname: str | os.PathLike[str], *, recursive: bool = False) -> list[str]:
        pathname = os.fspath(pathname)
        resolved = self._resolve(pathname)
        matches = _glob_mod.glob(str(resolved), recursive=recursive)
        if os.path.isabs(pathname):
            return matches
        from .tools._workspace_files import workspace_relative
        return [workspace_relative(self._workspace_root, Path(match)) or os.path.relpath(match, self._workspace_root)
                for match in matches]

    def iglob(self, pathname: str | os.PathLike[str], *, recursive: bool = False):
        return iter(self.glob(pathname, recursive=recursive))

    def __getattr__(self, name: str):
        raise AttributeError(
            f"glob.{name} is not available in run_code. Available (workspace-scoped): "
            "glob, iglob, escape."
        )



class _SafeShutil:
    """Copy existing workspace files or read-only skill resources without a shell."""

    def __init__(self, workspace_dir: Path, project_workspace_dir: Path | None = None):
        self._read = _make_workspace_resolver(workspace_dir, project_workspace_dir, read_only=True)
        self._write = _make_workspace_resolver(workspace_dir, project_workspace_dir)

    def _copy(self, operation, src, dst, *, directory_allowed):
        source = self._read(src)
        destination = self._write(dst)
        result = dst
        if directory_allowed and destination.is_dir():
            result = os.path.join(dst, source.name)
            destination = self._write(result)
        operation(source, destination)
        return result

    def copyfile(self, src, dst):
        return self._copy(_shutil_mod.copyfile, src, dst, directory_allowed=False)

    def copy(self, src, dst):
        return self._copy(_shutil_mod.copy, src, dst, directory_allowed=True)

    def copy2(self, src, dst):
        return self._copy(_shutil_mod.copy2, src, dst, directory_allowed=True)

    def __getattr__(self, name):
        raise AttributeError(f"shutil.{name} is not available in run_code. Available: copy, copyfile, copy2.")


# Two chats can use different skill libraries with the same module name.
# sys.path and sys.modules are still process-wide. Serialize only the load,
# never calls to the imported functions or the rest of the code run.
_stimpack_import_lock = threading.RLock()


def _make_safe_import(
    stimpack_modules: dict[str, Path] | None = None,
    extra_modules: dict[str, Any] | None = None,
    safe_os: "_SafeOS | None" = None,
    safe_glob: "_SafeGlob | None" = None,
    safe_shutil: "_SafeShutil | None" = None,
):
    """Build a safe __import__ that allows whitelisted modules + stimpack lib modules.

    ``extra_modules`` is a per-invocation override for callers that need to
    expose a module the global allow-list doesn't cover — e.g. the flow
    builder needs ``stimma.flow`` visible so ``from stimma.flow import …``
    resolves inside the sandbox.
    """
    _stimpack_module_cache: dict[str, Any] = {}

    def _load_stimpack_module(name: str) -> Any:
        """Load a stimpack module by temporarily inserting its lib dir into sys.path."""
        if name in _stimpack_module_cache:
            return _stimpack_module_cache[name]
        import importlib
        import sys as _sys
        top_level = name.split(".")[0]
        lib_dir = stimpack_modules.get(top_level) if stimpack_modules else None
        if lib_dir is None:
            raise ImportError(_import_denied_message(name))
        lib_dir_str = str(lib_dir)
        # Clear stale sys.modules entries for this stimpack module tree
        stale_keys = [k for k in list(_sys.modules) if k == top_level or k.startswith(top_level + ".")]
        for k in stale_keys:
            del _sys.modules[k]
        # Temporarily insert lib dir into sys.path
        _sys.path.insert(0, lib_dir_str)
        try:
            mod = importlib.import_module(name)
        finally:
            if lib_dir_str in _sys.path:
                _sys.path.remove(lib_dir_str)
        from .source_tags import use_sandbox_numpy
        for loaded in [m for k, m in list(_sys.modules.items()) if k == top_level or k.startswith(top_level + ".")]:
            use_sandbox_numpy(loaded, _SANDBOX_NUMPY)
        _stimpack_module_cache[name] = mod
        return mod

    def _safe_import(name: str, globals=None, locals=None, fromlist=(), level: int = 0):
        if level != 0:
            raise ImportError("Relative imports are not allowed in run_code")
        if extra_modules and name in extra_modules:
            return extra_modules[name]
        if name in ALLOWED_MODULES:
            if not fromlist and "." in name:
                root = name.split(".")[0]
                if root == "os":
                    return safe_os if safe_os is not None else SimpleNamespace(path=os.path)
                return ALLOWED_MODULES[root]
            return ALLOWED_MODULES[name]
        # Allowed packages lazily import their own submodules (numpy pulls in
        # numpy.core._methods on np.array, PIL loads codec plugins). Blocking
        # those breaks basic usage of the package itself, so permit any
        # submodule of an allowed top-level package.
        top_level = name.split(".")[0]
        if top_level in ALLOWED_MODULES and top_level in ("numpy", "PIL", "urllib", "aiohttp", "asyncio", "collections", "datetime", "json"):
            module = _importlib.import_module(name)
            # __import__('PIL.Image') returns PIL for `import PIL.Image as X`;
            # a from-import returns the requested module. Returning the child
            # in both cases makes X become PIL.Image.Image (the image class).
            return module if fromlist else ALLOWED_MODULES[top_level]
        if name == "os":
            return safe_os if safe_os is not None else SimpleNamespace(path=os.path)
        if name == "time":
            return _SAFE_TIME
        if name == "_strptime":
            # Imported by datetime.strptime from inside C code (see _SafeTime).
            return _importlib.import_module("_strptime")
        if name == "glob" and safe_glob is not None:
            return safe_glob
        if name == "shutil" and safe_shutil is not None:
            return safe_shutil
        if name == "subprocess":
            # The one thing agents reach for subprocess for is ffmpeg — point
            # them at the sanctioned surface instead of a bare denial.
            raise ImportError(
                "Import 'subprocess' is not allowed in run_code. For ffmpeg/ffprobe "
                "use the built-in helpers: r = await stimma.ffmpeg('-y', '-i', 'in.mp4', ..., 'out.mp4') "
                "(also stimma.ffprobe). They run in the workspace and return .returncode/.stdout/.stderr. "
                "For other shell commands use the bash agent tool outside run_code."
            )
        # Check stimpack modules
        if stimpack_modules:
            top_level = name.split(".")[0]
            if top_level in stimpack_modules:
                with _stimpack_import_lock:
                    return _load_stimpack_module(name)
        raise ImportError(_import_denied_message(name))

    return _safe_import


def _make_safe_open(workspace_dir: Path, project_workspace_dir: Path | None = None):
    from .source_tags import note_read
    resolve = _make_workspace_resolver(workspace_dir, project_workspace_dir)
    resolve_read = _make_workspace_resolver(workspace_dir, project_workspace_dir, read_only=True)

    def _safe_open(file: str | os.PathLike[str], mode: str = "r", *args, **kwargs):
        resolver = resolve if any(flag in mode for flag in "wax+") else resolve_read
        note_read(file, mode)
        return py_builtins.open(resolver(file), mode, *args, **kwargs)

    return _safe_open


def build_safe_builtins(
    workspace_dir: Path,
    printer,
    stimpack_modules: dict[str, Path] | None = None,
    project_workspace_dir: Path | None = None,
    extra_modules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    safe_os = _SafeOS(workspace_dir, project_workspace_dir)
    safe_glob = _SafeGlob(workspace_dir, project_workspace_dir)
    safe_shutil = _SafeShutil(workspace_dir, project_workspace_dir)
    return {
        "__import__": _make_safe_import(stimpack_modules, extra_modules, safe_os, safe_glob, safe_shutil),
        # `class` statements compile to a __build_class__ call — without it the
        # sandbox can't define classes at all.
        "__build_class__": py_builtins.__build_class__,
        "__name__": "run_code",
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
        "open": _make_safe_open(workspace_dir, project_workspace_dir),
        "ord": ord,
        "pow": pow,
        "print": printer,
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
        # Exceptions: user code legitimately raises and catches these; a bare
        # `except ValueError:` must not itself NameError.
        "ArithmeticError": ArithmeticError,
        "AssertionError": AssertionError,
        "AttributeError": AttributeError,
        "BaseException": BaseException,
        "Exception": Exception,
        "FileExistsError": FileExistsError,
        "FileNotFoundError": FileNotFoundError,
        "IOError": IOError,
        "IndexError": IndexError,
        "IsADirectoryError": IsADirectoryError,
        "KeyError": KeyError,
        "LookupError": LookupError,
        "NameError": NameError,
        "NotADirectoryError": NotADirectoryError,
        "NotImplementedError": NotImplementedError,
        "OSError": OSError,
        "OverflowError": OverflowError,
        "PermissionError": PermissionError,
        "RecursionError": RecursionError,
        "RuntimeError": RuntimeError,
        "StopAsyncIteration": StopAsyncIteration,
        "StopIteration": StopIteration,
        "TimeoutError": TimeoutError,
        "TypeError": TypeError,
        "UnicodeDecodeError": UnicodeDecodeError,
        "UnicodeEncodeError": UnicodeEncodeError,
        "UnicodeError": UnicodeError,
        "ValueError": ValueError,
        "ZeroDivisionError": ZeroDivisionError,
    }


@dataclass
class ControlNetInput:
    """Result of controlnet preprocessing, passable as an input_images item."""
    preprocessed_path: str
    original_media_id: int
    preprocessor: str
    preprocessor_params: dict[str, Any] | None
    width: int
    height: int


@dataclass
class ToolResult:
    path: Path
    width: int | None = None
    height: int | None = None
    seed: int | None = None
    tool_name: str | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0
    media_id: int | None = None
    task_type: str | None = None
    input_media_ids: list[int] = field(default_factory=list)
    prompt: str | None = None
    # The prompt the model actually received, when it differs from what was written
    # (a rewrite, or with vary its choices filled in).
    sent_prompt: str | None = None
    # With vary: what this image drew ({choice: value}) and the seed that repeats it.
    choices: dict[str, Any] | None = None
    draw_seed: int | None = None

    def open(self) -> Image.Image:
        from utils.image_ops import open_oriented
        from .source_tags import tag
        image = open_oriented(self.path)
        return tag(image, (self.media_id,)) if self.media_id is not None else image

    def __getitem__(self, key: str) -> Any:
        """Allow dict-style access (result['media_id']) alongside dot notation."""
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)


@dataclass
class AVToolResult:
    """Completed ffmpeg/ffprobe run — mirrors subprocess.CompletedProcess."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    def __repr__(self) -> str:
        # ffmpeg banners run to kilobytes; keep the default repr readable.
        tail = self.stderr[-300:] if self.stderr else ""
        return (
            f"AVToolResult(returncode={self.returncode}, "
            f"stdout={len(self.stdout)} chars, stderr tail={tail!r})"
        )




# Progress batches whose code is still running in this process, as (profile,
# item id). The stale-item cleanup must leave these alone: a backgrounded run
# keeps filling its batch after the agent's turn ends. A restart empties this,
# so batches it orphaned are still marked interrupted.
_live_progress_items: set[tuple[str, int]] = set()


def is_progress_live(item_id: int) -> bool:
    return (get_current_profile(), item_id) in _live_progress_items


class ProgressTracker:
    """tqdm-compatible progress tracker that streams to the frontend.

    Supports both tqdm patterns:
      for item in tqdm(items, desc="Working"):     # wrap iterable
      pbar = tqdm(total=10, desc="Working")        # manual update

    Extended with preview= kwarg on update() for thumbnail previews.
    DB/WS creation is deferred to the first _flush_progress() call.
    """

    def __init__(
        self,
        iterable=None,
        desc: str | None = None,
        total: int | None = None,
        *,
        # Internal — set by SDK, not by user code
        _chat_id: int | None = None,
        _sdk: "StimmaSDK | None" = None,
        # Accept any other tqdm kwargs silently
        **kwargs,
    ):
        self._iterable = iterable
        self._title = desc
        if total is not None:
            self._total = total
        elif iterable is not None:
            try:
                self._total = len(iterable)
            except (TypeError, AttributeError):
                self._total = 0
        else:
            self._total = 0
        self._chat_id = _chat_id
        self._item_id: int | None = None  # set on first flush
        self._current = 0
        self._previews: list[int] = []
        self._pending_lock = threading.Lock()
        self._pending_state: dict | None = None
        self._completed = False
        self._status = "in_progress"

        # Auto-register with SDK
        if _sdk is not None:
            _sdk._progress_trackers.append(self)

    def __iter__(self):
        if self._iterable is None:
            return
        for item in self._iterable:
            yield item
            self.update(1)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def __len__(self):
        return self._total

    def update(self, n: int = 1, *, preview: "ToolResult | int | None" = None):
        """Increment counter. Extended with preview= for thumbnail previews."""
        self._current = min(self._current + n, self._total)
        if preview is not None:
            media_id = preview.media_id if isinstance(preview, ToolResult) else preview
            if media_id is not None:
                self._add_preview(media_id)
        self._pending_update = self._build_state()

    def _add_preview(self, media_id: int):
        if media_id not in self._previews:
            self._previews.append(media_id)
        self._pending_update = self._build_state()

    def set_description(self, desc: str | None = None, refresh: bool = True):
        """tqdm-compatible description setter."""
        self._title = desc
        self._pending_update = self._build_state()

    def set_postfix(self, **kwargs):
        """Accept tqdm set_postfix calls silently."""
        pass

    def close(self):
        """Accept tqdm close() calls silently."""
        pass

    def _build_state(self) -> dict:
        title, current, total = self._title, self._current, self._total
        return {
            "item_id": self._item_id,
            "display_data": {
                "title": title,
                "status": self._status,
                "current": current,
                "total": total,
                "previews": list(self._previews),
            },
        }

    @property
    def _pending_update(self) -> dict | None:
        with self._pending_lock:
            return self._pending_state

    @_pending_update.setter
    def _pending_update(self, state: dict | None):
        with self._pending_lock:
            self._pending_state = state

    def _take_pending(self) -> dict | None:
        # Code updates from the worker while the application flushes progress.
        # Taking an update must not erase a newer worker update.
        with self._pending_lock:
            pending = self._pending_state
            self._pending_state = None
            return pending

    def _mark_completed(self, status: str = "completed"):
        # Finalizing the whole script must not overwrite an earlier batch's
        # failure/cancellation, or cancel a batch that already succeeded.
        if self._completed:
            status = self._status
        if status == "completed":
            self._current = self._total
        self._completed = True
        self._status = status
        self._pending_update = self._build_state()


class MediaRecord(dict):
    """Library result: a dict that also supports attribute access.

    Tool calls return ToolResults with ``.path`` / ``.media_id``; agents
    naturally write ``info.path`` on library results too. Support both
    spellings instead of failing the intuitive one.
    """

    def __missing__(self, key):
        raise KeyError(f"{key!r} — available fields: {', '.join(sorted(self.keys()))}")

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(
                f"{name!r} — available fields: {', '.join(sorted(self.keys()))}"
            ) from None


class StimmaLibraryAPI:
    def __init__(self, sdk: "StimmaSDK"):
        self._sdk = sdk

    @staticmethod
    def _with_markers(filters, markers):
        if markers is None:
            return filters
        if filters and "markers" in filters:
            raise ValueError("Pass markers or filters.markers only once")
        return {**(filters or {}), "markers": markers}

    async def search(
        self,
        query: str | list[str],
        limit: int = 20,
        tags: list[str] | None = None,
        *,
        search_fields: str = "prompt",
        markers: list[str | int] | None = None,
        filters: dict | None = None,
        offset: int = 0,
        scope: str = "assets",
    ) -> list[dict[str, Any]]:
        from .tools.library import _search

        raw = await _search(
            self._sdk.session, query=query, search_fields=search_fields, limit=limit,
            project_id=self._sdk.project_id,
            filters=self._with_markers(filters, markers), tags=tags, offset=offset, scope=scope, chat_id=self._sdk.chat_id,
        )
        if raw.startswith("Error:"):
            raise ValueError(raw)
        return [] if raw == "No results found." else [MediaRecord(i) for i in json.loads(raw)]

    async def inventory(self, query: str | list[str] | None = None, *, markers: list[str | int] | None = None,
                        filters: dict | None = None, limit: int = 40, offset: int = 0,
                        scope: str = "assets") -> dict[str, Any]:
        """A shortlist with prompt snippets, markers and direct source IDs in one page."""
        from .tools.library import _browse

        filters = self._with_markers(filters, markers)
        if query is not None:
            if filters and "prompt_query" in filters:
                raise ValueError("Pass query or filters.prompt_query only once")
            filters = {**(filters or {}), "prompt_query": query}
        page = json.loads(await _browse(
            self._sdk.session, query=None, tags=None, filters=filters, sort_by=None, random_seed=None,
            limit=limit, offset=offset, project_id=self._sdk.project_id, scope=scope,
            chat_id=self._sdk.chat_id, inventory=True,
        ))
        page["items"] = [MediaRecord(item) for item in page["items"]]
        if not page["total"] or page["has_more"]:
            page["hint"] = (
                "Search matches any listed prompt term. Use filters for media_types, filenames or models. "
                "See await stimma.library.schema() and await stimma.library.options('models')."
            )
        return page

    async def browse(
        self,
        limit: int = 20,
        tags: list[str] | None = None,
        *,
        filters: dict | None = None,
        query: str | None = None,
        offset: int = 0,
        sort_by: str = "created_desc",
        random_seed: int | None = None,
        scope: str = "assets",
    ) -> list[dict[str, Any]]:
        """List-compatible browse; query() returns pagination information too."""
        page = await self.query(filters=filters, query=query, tags=tags, limit=limit, offset=offset,
                                sort_by=sort_by, random_seed=random_seed, scope=scope)
        return page["items"]

    async def query(self, filters: dict | None = None, *, query: str | None = None,
                    tags: list[str] | None = None, limit: int = 20, offset: int = 0,
                    sort_by: str = "created_desc", random_seed: int | None = None,
                    scope: str = "assets") -> dict[str, Any]:
        """Find items. Returns items, total, has_more, offset and applied_filters.

        schema() describes matching and scopes; options() discovers recorded
        values. Use lineage() for ancestor conditions and source/output pairs.
        """
        from .tools.library import _browse

        raw = await _browse(
            self._sdk.session, query=query, tags=tags, filters=filters,
            sort_by=sort_by, random_seed=random_seed, limit=limit, offset=offset,
            project_id=self._sdk.project_id, scope=scope, chat_id=self._sdk.chat_id,
        )
        parsed = json.loads(raw)
        parsed["items"] = [MediaRecord(item) for item in parsed["items"]]
        return parsed

    async def schema(self) -> dict[str, Any]:
        """Discover query fields, text/glob matching, scopes and lineage semantics."""
        from .tools.library import _browse_schema
        return _browse_schema()

    async def options(self, facet: str, *, filters: dict | None = None,
                      query: str | None = None, limit: int = 25,
                      cursor: str | None = None, scope: str = "assets") -> dict[str, Any]:
        """Discover facet values/counts (including models, loras, task_types)."""
        from .tools.library import _browse_options
        raw = await _browse_options(self._sdk.session, facet, filters, query, limit, cursor,
                                   scope=scope, project_id=self._sdk.project_id,
                                   chat_id=self._sdk.chat_id)
        if raw.startswith("Error:"):
            raise ValueError(raw)
        return json.loads(raw)

    async def inspect(self, media_ids: list[int]) -> dict[str, Any]:
        """Batch metadata/history without copying files; unavailable IDs retain status."""
        from .library_graph import inspect_media
        return await inspect_media(self._sdk.session, media_ids)

    async def get(self, media_id: int) -> "MediaRecord":
        raw = await get_media_for_workspace(
            session=self._sdk.session,
            media_id=media_id,
            workspace_dir=self._sdk.workspace_dir,
        )
        return MediaRecord(json.loads(raw))

    async def by_hash(self, file_hash: str) -> "MediaRecord":
        """Resolve a content hash (as sprite documents reference media) to a
        library record, copying the file into the workspace like ``get``."""
        from sqlalchemy import select as _select

        from database import MediaItem as _MediaItem

        digest = (file_hash or "").strip().lower()
        if not digest:
            raise ValueError("by_hash() needs a hex content hash")
        row = await self._sdk.session.scalar(
            _select(_MediaItem)
            .where(
                _MediaItem.file_hash == digest,
                _MediaItem.deleted_at.is_(None),
                _MediaItem.deletion_pending_at.is_(None),
                _MediaItem.ephemeral_run_id.is_(None),
            )
            .order_by(_MediaItem.id.desc())
            .limit(1)
        )
        if row is None:
            raise LookupError(f"No library media with hash {digest[:12]}…")
        return await self.get(row.id)

    async def export(self, media_id: int, format: str, **options: Any) -> list[str]:
        """Export a library item the way the Export dialog does; files land in
        the workspace and their paths are returned.

        Sprites (``.stimmasprite.json``) support every target the dialog offers:
        atlas-hash, atlas-array, godot, unity, unreal, gamemaker, rpgmaker,
        defold, libgdx, cocos2d, frames, grid-sheet, strips, stills, gif, webp,
        apng, mp4. Options mirror the dialog (animations=[...], directions=[...],
        trim=, padding=, extrude=, scale=, power_of_two=, background=,
        image_format=, walk=, sizes=[...]). Zips are unpacked into a folder
        named after the export so the manifest sits beside the files.

        Prints with a physical size and layouts also take ``"print-pdf"``: a
        press-ready PDF at the trim size plus bleed with crop marks (options
        ``bleed=`` in inches, default 0.125; ``crop_marks=``; ``dpi=`` 300 or
        600 for prints). Edited prints keep their saved resolution. Omit
        dpi and use bleed=0 if the edits change the edges.
        """
        import asyncio as _asyncio

        from database import MediaItem as _MediaItem
        from sprite_document import is_sprite_format
        from sprite_export import (
            SpriteExportError,
            SpriteExportOptions,
            load_sprite_source,
            run_sprite_export,
            unpack_export,
        )

        item = await self._sdk.session.get(_MediaItem, media_id)
        if item is None or item.deleted_at is not None:
            raise LookupError(f"No library media {media_id}")
        from .file_sources import note_written

        def made(paths: list[Path]) -> list[str]:
            for path in paths:
                if path.is_file():
                    note_written(self._sdk.workspace_dir, path, [media_id])
            return [str(path) for path in paths]

        if format == "print-pdf":
            return made([await self._export_print_pdf(item, **options)])
        if not is_sprite_format(item.file_format):
            raise ValueError(
                f"export() supports sprite documents; media {media_id} is a {item.file_format}. "
                "Other types export through the app's Export dialog."
            )
        try:
            source = await load_sprite_source(self._sdk.session, item)
            result = await _asyncio.to_thread(
                run_sprite_export, source, SpriteExportOptions(format=format, **options)
            )
        except SpriteExportError as exc:
            raise ValueError(str(exc)) from exc
        if result.media_type == "application/zip":
            out_dir = self._sdk.workspace_dir / Path(result.filename).stem
        else:
            out_dir = self._sdk.workspace_dir
        return await _asyncio.to_thread(made, list(unpack_export(result, out_dir)))

    async def _export_print_pdf(self, item: Any, *, bleed: float | None = None, crop_marks: bool = True,
                                dpi: float | None = None) -> Path:
        from core.profile_context import get_current_profile
        from print_shop import PrintShopError
        from print_shop_export import layout_print_pdf, scalable_print_pdf
        from scalable_image_bundle import ScalableSourceMissingInputError, load_scalable_source

        if item.file_format == "stimmalayout":
            if dpi is not None:
                raise ValueError("print-pdf keeps a layout as vector art; dpi= applies to prints only")
            result = await layout_print_pdf(item, bleed_in=bleed, crop_marks=crop_marks)
        else:
            from scalable_image_bundle import load_print_edits

            edits = await load_print_edits(self._sdk.session, item.id, get_current_profile())
            try:
                loaded = None if edits else await load_scalable_source(self._sdk.session, item.id, get_current_profile())
            except ScalableSourceMissingInputError as exc:
                raise ValueError(f"This print cannot be re-rendered: {exc}") from exc
            if loaded is None and edits is None:
                raise ValueError(
                    f"print-pdf exports prints and layouts; media {item.id} is a plain {item.file_format} image"
                )
            try:
                result = await scalable_print_pdf(self._sdk.session, item, loaded, bleed_in=bleed,
                                                  crop_marks=crop_marks, dpi=dpi, edits=edits)
            except PrintShopError as exc:
                raise ValueError(str(exc)) from exc
        out = self._sdk.workspace_dir / result.filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.data)
        w, h = result.trim_in
        print(f"[print-pdf] {out.name}: {w:g} x {h:g} in trim, {result.bleed_in:g} in bleed"
              f"{', crop marks' if crop_marks else ''}")
        for warning in result.warnings:
            print(f"[print-pdf] warning: {warning}")
        return out

    async def lineage(self, media_id: int | None = None, *, media_ids: list[int] | None = None,
                      direction: str = "parents", relationship: str = "derived",
                      filters: dict | None = None, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        """Traverse recorded edges; returns roots, edges, items, total and has_more.

        parents/children are immediate; ancestors/descendants are recursive.
        Filters apply to reached endpoints, never prune intermediate steps.
        Each edge preserves root, source/output IDs, task, relationship and order.
        """
        from .library_graph import traverse_lineage
        from .tools.library import _collect_media_ids
        return await traverse_lineage(self._sdk.session, _collect_media_ids(media_id, media_ids),
                                      direction=direction, relationship=relationship,
                                      filters=filters, limit=limit, offset=offset)

    async def generation_params(self, media_id: int) -> dict[str, Any]:
        """Return a flat dict of params that reproduces an existing image.

        Contains tool_id, prompt, seed, loras as [{path, weight}], width,
        height, and input_images for image-to-image sources. To remix, prefer
        stimma.library.regenerate(media_id, **overrides); or read it, change a
        field, and re-run the tool imported from stimma.tools.<task>.
        """
        from .tools.library import fetch_generation_params

        return await fetch_generation_params(self._sdk.session, media_id)

    async def regenerate(self, media_id: int, **overrides: Any) -> "ToolResult":
        """Reproduce an existing image, overriding any params you pass.

        Convenience that fetches the original generation params and re-dispatches
        the tool. Pass overrides as flat kwargs (loras=..., prompt=..., seed=...).
        Pass seed=None for a fresh random seed:

            result = await stimma.library.regenerate(123, loras=[{"path": "new_style"}])
        """
        from .tools.library import fetch_generation_params

        params = await fetch_generation_params(self._sdk.session, media_id)
        params.update(overrides)
        if not params.get("tool_id"):
            raise RuntimeError(
                f"Media {media_id} has no recorded generating tool (imported/external image) — "
                "pass tool_id= to regenerate it."
            )
        return await self._sdk._dispatch_tool(**params)

    async def save(
        self,
        item: "ToolResult | Image.Image | str | Path | None" = None,
        tags: list[str] | None = None,
        inspired_by: int | Sequence[int] | None = None,
        sources: int | Sequence[int] | None = None,
        path: "str | Path | None" = None,
        based_on: int | None = None,
    ) -> dict[str, Any]:
        """Save to the library. Accepts a ToolResult, a PIL Image, or a
        workspace path (``path=`` is an alias for a path item).

        What the file was made from is already known for images opened and
        saved with PIL or numpy, and for files made by the SDK, by
        stimma.ffmpeg or by a media program in bash.
        sources=[media ids] adds any that could not be seen. based_on=media id
        names the one source a file made from several is a changed version of
        (a photo with a logo added is based on the photo)."""
        return await self._save_payload(item, tags, inspired_by, sources, path,
                                        materialize_asset=True, based_on=based_on)

    async def _save_payload(self, item=None, tags=None, inspired_by=None,
                            sources=None, path=None, *, materialize_asset=False, based_on=None):
        if item is None:
            item = path
        if item is None:
            raise TypeError("library.save() needs an item: a ToolResult, PIL Image, or workspace path")
        if isinstance(item, Image.Image):
            # A PIL Image composed in code: write it to the workspace first.
            digest = hashlib.sha1(item.tobytes()).hexdigest()[:10]
            fname = f"composed_{digest}.png"
            img_path = self._sdk.workspace_dir / fname
            png_compatible(item).save(img_path, format="PNG")
            # This write is the platform's, on the app loop: record what the
            # image carried ourselves.
            from .file_sources import note_written
            from .source_tags import sources_of
            note_written(self._sdk.workspace_dir, img_path, sources_of(item))
            item = str(img_path)
        provenance = None
        if isinstance(item, ToolResult):
            provenance = {
                "task_type": item.task_type or "code",
                "tool_id": item.tool_name,
                "parameters": item.parameters,
                "seed": item.seed,
                "source_media_ids": item.input_media_ids,
                "prompt": item.prompt or (item.parameters or {}).get("prompt") or "",
            }
            # The provider already recorded the whole story on its own result
            # (prompt, model, generator, every parameter). The library copy must
            # say exactly the same thing, whichever surface asked for the run:
            # tool view, agent, Flow or MCP all land here.
            origin_gen: dict = {}
            if item.media_id is not None:
                origin = await self._sdk.session.get(MediaItem, item.media_id)
                if origin is not None and origin.generation_metadata:
                    try:
                        origin_gen = json.loads(origin.generation_metadata)
                    except (TypeError, json.JSONDecodeError):
                        origin_gen = {}
                if origin_gen:
                    provenance["parameters"] = {
                        **(origin_gen.get("parameters") or {}),
                        **(item.parameters or {}),
                    }
                    for key in ("prompt", "negative_prompt", "model", "generator", "prompt_metadata"):
                        if origin_gen.get(key) and not provenance.get(key):
                            provenance[key] = origin_gen[key]
                    provenance["task_type"] = origin_gen.get("task_type") or provenance["task_type"]
                    provenance["tool_id"] = origin_gen.get("tool_id") or provenance["tool_id"]
            # Inputs and history are the tool's own record of them. A result
            # with no record gets them rebuilt from its first input.
            if isinstance(origin_gen.get("source_inputs"), list) and origin_gen["source_inputs"]:
                provenance["source_inputs"] = origin_gen["source_inputs"]
                provenance["lineage_trace"] = origin_gen.get("lineage_trace") or []
            elif item.input_media_ids:
                base = await self._sdk._build_edit_provenance(item.input_media_ids, base=item.input_media_ids[0])
                provenance["lineage_trace"] = base.get("lineage_trace", [])
                provenance["source_inputs"] = base.get("source_inputs", [])
            path = item.path
        else:
            # Recorded sources (image tags, stimma.ffmpeg, join_video) plus
            # declared ones; save_workspace_file resolves both.
            path = Path(item)
            full = self._sdk._resolve_path(path)
            if not sources and based_on is None:
                await self._sdk._note_unsourced(self._sdk.session, full)

        if not materialize_asset and self._sdk.chat_id is None:
            raise ValueError("Agent draft requires a chat")
        raw = await save_workspace_file(
            session=self._sdk.session,
            path=str(path),
            workspace_dir=self._sdk.workspace_dir,
            save_tags=tags,
            provenance=provenance,
            inspired_by=inspired_by,
            project_id=self._sdk.project_id,
            chat_id=self._sdk.chat_id,
            materialize_asset=materialize_asset,
            sources=None if provenance is not None else (
                [sources] if isinstance(sources, int) else list(sources or [])),
            based_on=None if provenance is not None else based_on,
        )
        if isinstance(raw, str) and raw.startswith("Error:"):
            raise RuntimeError(raw[6:].strip())
        return json.loads(raw)


class PackageDraft:
    """A package being assembled from code: members, recipe runs, extras, a cover.

    Members are library media. Unchanged workspace copies reuse their library
    asset; new files and unsaved ToolResults are retained as Media with lineage,
    without creating standalone library Assets.
    ``save()`` writes the bundle and returns its media id; commit it with
    ``stimma.show(media_id=..., role="final")`` like any produced result.
    """

    def __init__(self, sdk: "StimmaSDK", title: str, *, slug: str | None = None):
        from packages.bundle import PackageBuilder
        from core.profile_context import get_current_profile as _profile

        self._sdk = sdk
        self._builder = PackageBuilder(
            sdk.session,
            profile_id=_profile(),
            title=title,
            slug=slug,
            chat_id=sdk.chat_id,
            project_id=sdk.project_id,
            source="agent_v2_run_code",
        )
        self.media_id: int | None = None

    @property
    def title(self) -> str:
        return self._builder.title

    async def _media_id_for(self, item: Any, *, sources: Sequence[int] | None = None) -> int:
        if isinstance(item, bool):
            raise TypeError("member must be a media id, ToolResult, or workspace path")
        if isinstance(item, int):
            return item
        if isinstance(item, ToolResult):
            if item.media_id is None:
                saved = await self._sdk.library._save_payload(item)
                return int(saved["media_id"])
            return int(item.media_id)
        if isinstance(item, (str, Path)):
            text = str(item)
            if text.isdigit():
                return int(text)
            # A selected library asset is often handed back as its workspace
            # copy. Preserve that asset identity before the import pipeline
            # normalizes formats such as SVG. Edited/new files still import.
            if not sources:
                from .file_sources import library_item_for_file
                resolve = _make_workspace_resolver(
                    self._sdk.workspace_dir, self._sdk.project_workspace_dir, read_only=True)
                path = resolve(text)
                if path.is_file():
                    from packages.manifest import sha256_file
                    existing_id = await library_item_for_file(self._sdk.session, path)
                    existing = await self._sdk.session.get(MediaItem, existing_id) if existing_id is not None else None
                    if (existing is not None and existing.ephemeral_run_id is None and Path(existing.file_path).is_file()
                            and sha256_file(Path(existing.file_path)) == existing.file_hash):
                        return int(existing.id)
            saved = await self._sdk.library._save_payload(text, sources=list(sources) if sources else None)
            return int(saved["media_id"])
        raise TypeError(f"member must be a media id, ToolResult, or workspace path; got {type(item).__name__}")

    async def add_member(self, item: Any, *, role: str | None = None, sources: Sequence[int] | None = None) -> str:
        """Add a library item (media id / ToolResult / workspace path). Returns the member id."""
        media_id = await self._media_id_for(item, sources=sources)
        return await self._builder.add_member(media_id, role=role)

    async def replace_member(self, member_id: str, item: Any, *, sources: Sequence[int] | None = None) -> None:
        """Replace a source, preserving its id/path. Rerun affected recipes before saving."""
        await self._builder.replace_member(member_id, await self._media_id_for(item, sources=sources))

    async def rerun(self, run_id: str, params: dict[str, Any] | None = None) -> str:
        """Rebuild one existing run in place; all other runs remain byte-identical."""
        return await self._builder.rerun(run_id, params)

    async def run(self, recipe: str, inputs: dict[str, Any], params: dict[str, Any] | None = None) -> str:
        """Run a recipe. ``inputs`` maps each role to a member id or anything add_member accepts.

        Returns the run id. Deterministic and memoized: the same inputs and
        params never build twice.
        """
        resolved: dict[str, str] = {}
        known = {m.id for m in self._builder.members}
        extras = {extra.rel_path: extra.source for extra in self._builder.extras}
        for role, value in (inputs or {}).items():
            if isinstance(value, str) and value in known:
                resolved[role] = value
            else:
                source = extras.get(value, value) if isinstance(value, str) else value
                resolved[role] = await self.add_member(source, role=role)
        return await self._builder.run(recipe, resolved, params or {})

    def add_file(self, path: "str | Path", *, name: str | None = None) -> str:
        """Include a loose file without moving it. Returns a bundle ref, also accepted by run()."""
        resolved = self._sdk.workspace_dir / str(path) if not Path(str(path)).is_absolute() else Path(str(path))
        return self._builder.add_extra(resolved, name=name)

    def replace_file(self, ref: str, path: "str | Path") -> str:
        """Replace a loose extra at its manifest path, preserving its name and path."""
        source = Path(str(path))
        if not source.is_absolute():
            source = self._sdk.workspace_dir / source
        return self._builder.replace_extra(ref, source)

    def set_tile(self, image: "str | Path | bytes") -> None:
        """Set the square shown for this package in the library.

        A workspace path or image bytes. Recipes supply a sensible one; set
        yours when you can present the work better. Never part of the
        deliverable the recipient receives.
        """
        if isinstance(image, (bytes, bytearray)):
            self._builder.set_tile(bytes(image))
            return
        text = str(image)
        candidate = Path(text) if Path(text).is_absolute() else self._sdk.workspace_dir / text
        if not candidate.is_file():
            raise FileNotFoundError(f"tile image not found in workspace: {image}")
        self._builder.set_tile(candidate)

    def set_cover(self, html: str) -> None:
        """Author the cover: an HTML string, or a workspace path to one."""
        text = str(html)
        if "<" not in text:
            candidate = self._sdk.workspace_dir / text
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
            else:
                raise FileNotFoundError(f"cover file not found in workspace: {html}")
        self._builder.set_cover(text)

    async def manifest(self) -> dict[str, Any]:
        """Current members, runs and exact bundle-relative file paths. No save required."""
        return await asyncio.to_thread(self._builder.manifest)

    async def preview(self) -> str:
        """Write a snapshot (index.html and all files) inside the chat workspace.

        Returns the workspace-relative directory. Inspect it with read_file,
        glob or view_image. This does not save a library item. Changes to the
        snapshot do not change the draft; attach authored HTML with set_cover.
        Continue in a later code call with await stimma.packages.open(directory).
        """
        from uuid import uuid4

        relative = Path("package-previews") / f"{self._builder.slug}-{uuid4().hex[:12]}"
        destination = _make_workspace_resolver(self._sdk.workspace_dir)(relative)
        await asyncio.to_thread(self._builder._assemble, self._builder.manifest(), destination)
        return relative.as_posix()

    async def preview_html(self, *, width: int = 1200) -> dict[str, Any]:
        """Render the complete responsive cover at a chosen width.

        Returns a full image and readable 960px-high slices, all workspace
        paths. This is the screen layout, not the PDF page layout. No save or
        change to the draft; inspect slices with view_image(detail="high").
        """
        from utils.local_render import MAX_PIXELS, gather_bundle_assets, render_html
        from PIL.PngImagePlugin import PngInfo

        if isinstance(width, bool) or not isinstance(width, int) or not 240 <= width <= 2560:
            raise ValueError("preview_html width must be an integer from 240 to 2560")
        relative = Path(await self.preview())
        destination = self._sdk.workspace_dir / relative
        html = (destination / "index.html").read_text(encoding="utf-8")
        data = await render_html(
            html.replace('loading="lazy"', 'loading="eager"'),
            width=width, height=None, dpr=1.0,
            max_auto_height=min(32768, MAX_PIXELS // width),
            assets=gather_bundle_assets(destination),
            queue_timeout_s=30.0, render_timeout_s=60.0,
        )
        image = Image.open(io.BytesIO(data)).convert("RGBA")
        target = destination / "_html-preview"
        target.mkdir()
        preview_info = PngInfo()
        preview_info.add_text("document-preview", "1")
        image.save(target / "full.png", pnginfo=preview_info)
        slices = []
        for index, top in enumerate(range(0, image.height, 928)):
            path = target / f"{index + 1:03}.png"
            image.crop((0, top, image.width, min(top + 960, image.height))).save(path, pnginfo=preview_info)
            slices.append(path.relative_to(self._sdk.workspace_dir).as_posix())
        return {"draft": relative.as_posix(), "image": (relative / "_html-preview/full.png").as_posix(),
                "slices": slices, "width": image.width, "height": image.height,
                "review_hint": "View slices with view_image(detail='high') through the footer. Check readable text, margins and clipped content."}

    async def preview_pdf(self) -> dict[str, Any]:
        """Render the draft's exported PDF and page images without saving it.

        Returns workspace-relative ``pdf`` and ``pages`` paths plus
        ``page_count``. Inspect page images with view_image, then revise the
        authored cover if content spills or a page needs a different layout.
        """
        from packages.print_cover import export_pdf
        from PIL.PngImagePlugin import PngInfo
        import pypdfium2 as pdfium

        relative = Path(await self.preview())
        destination = self._sdk.workspace_dir / relative
        data = await asyncio.to_thread(export_pdf, destination, validate_pages=True)
        (destination / "preview.pdf").write_bytes(data)
        pages_dir = destination / "_pdf-pages"
        pages_dir.mkdir()
        pages = []
        preview_info = PngInfo()
        preview_info.add_text("document-preview", "1")
        # PDFium runs synchronously here, never concurrently in worker threads.
        with pdfium.PdfDocument(data) as document:
            for index in range(len(document)):
                page = document[index]
                try:
                    scale = 1200 / max(page.get_size())
                    bitmap = page.render(scale=scale)
                    try:
                        path = pages_dir / f"{index + 1:03}.png"
                        bitmap.to_pil().save(path, pnginfo=preview_info)
                    finally:
                        bitmap.close()
                    pages.append(path.relative_to(self._sdk.workspace_dir).as_posix())
                finally:
                    page.close()
        return {"draft": relative.as_posix(), "pdf": (relative / "preview.pdf").as_posix(), "page_count": len(pages), "pages": pages,
                "review_hint": "View each page with view_image(detail='high'); low detail shrinks pages to 512px and hides text defects. Check actual typography, artwork contrast and spill pages."}

    async def save(self) -> int:
        """Write the authored package into the library. Returns its media id."""
        if not self._builder.cover_source:
            raise ValueError("Author the package cover with set_cover() before save(). Use preview() to inspect the draft without saving.")
        media, _asset = await self._builder.save()
        self._builder.cleanup()
        self.media_id = media.id
        return media.id


class StimmaPackagesAPI:
    """``stimma.packages``: build deliverables from library assets with deterministic recipes."""

    def __init__(self, sdk: "StimmaSDK"):
        self._sdk = sdk

    async def recipes(self) -> list[dict[str, Any]]:
        """Installed recipes with their input roles and parameters."""
        from core.profile_context import get_current_profile as _profile
        from packages.recipes import list_recipes

        return [spec.to_dict() for spec in list_recipes(_profile())]

    async def guidance(self, recipe_id: str) -> str:
        """Notes from one recipe about how to use it well.

        Fetch this when you are about to use a recipe, not before. Recipes
        carry their own knowledge so the packaging skill stays the same size
        however many are installed.
        """
        from core.profile_context import get_current_profile as _profile
        from packages.recipes import get_recipe

        spec = get_recipe(recipe_id, _profile())
        if spec is None:
            raise ValueError(f"no recipe named {recipe_id!r}")
        return (
            f"{spec.display_name} ({spec.id})\n{spec.description}\n\n"
            "Use these exact input role names and declared parameters in pkg.run():\n"
            + json.dumps({"inputs": [i.to_dict() for i in spec.inputs],
                          "params": [p.to_dict() for p in spec.params]}, indent=2)
            + "\n\n" + (spec.guidance or "")
        )

    def new(self, title: str, *, slug: str | None = None) -> PackageDraft:
        """Start a package. Add members, run recipes, set a cover, then save()."""
        return PackageDraft(self._sdk, title, slug=slug)

    async def open(self, media_id: int | str | Path) -> PackageDraft:
        """Open saved media, or resume a workspace snapshot returned by preview().

        Inspect manifest() and preview() for bearings; the editable cover is at
        _stimma/cover.src.html in the preview. Add members/runs or replace_member
        and rerun only affected runs. Save and show with revises=the existing asset.
        Python locals reset each code call. Pass the preview folder (or the
        `draft` returned by preview_html/preview_pdf) to continue unsaved edits.
        An integer media id always opens that saved revision, not a draft.
        """
        draft = PackageDraft(self._sdk, "Package")
        try:
            if isinstance(media_id, bool):
                raise TypeError("open requires a media id or workspace preview directory")
            if isinstance(media_id, int) or (isinstance(media_id, str) and media_id.isdigit()):
                await draft._builder.load(int(media_id))
            else:
                resolve = _make_workspace_resolver(self._sdk.workspace_dir,
                                                   self._sdk.project_workspace_dir, read_only=True)
                await draft._builder.load_snapshot(resolve(str(media_id)))
        except Exception:
            draft._builder.cleanup()
            raise
        return draft

    async def status(self, media_id: int) -> dict[str, Any]:
        """Stale members and runs for a saved package revision."""
        from packages.bundle import package_status

        media = await self._sdk.session.get(MediaItem, int(media_id))
        if media is None:
            raise ValueError(f"media {media_id} not found")
        return await package_status(self._sdk.session, media)


class StimmaTasksAPI:
    """``stimma.tasks``: this chat's background work.

    A run_code that kept going after its turn moved on (the user spoke, the
    user stopped and kept generating, or you asked for ``background=true``) is a
    task with an id like ``"bg-1"``. Each generation call in it is an item you
    can inspect and cancel.
    """

    def __init__(self, sdk: "StimmaSDK"):
        self._sdk = sdk

    async def list(self) -> list[dict[str, Any]]:
        """Background tasks in this chat, newest last: id, label, state, counts."""
        from .background import list_runs
        out = []
        for run in list_runs(self._sdk.chat_id):
            snap = await run.snapshot()
            snap.pop("items", None)
            out.append(snap)
        return out

    async def get(self, task_id: str) -> dict[str, Any]:
        """One task with every generation item.

        Each item has ``item`` (its number), ``tool``, ``prompt``, ``state``
        (preparing, queued, generating, done, failed, cancelled), ``runs_on``
        (the backend: e.g. a local ComfyUI or a cloud provider),
        ``generating_for_s``, ``elapsed_s``, and ``media_id`` once done.
        ``counts.waiting`` is calls in the code that haven't been made yet.
        ``state`` is running, completed or failed; a failed task has ``error``,
        the reason its code stopped (an import or a tool error, say).
        ``waiting_for`` is there while its code hasn't started because another
        chat's code is running; cancelling still ends it straight away.
        A long task lists every unfinished item but only its latest finished
        ones; ``earlier_items_finished`` counts the rest, and ``counts`` covers all.
        """
        from .background import get_run
        run = get_run(self._sdk.chat_id, task_id)
        if run is None:
            raise ValueError(
                f"No background task {task_id!r} is running in this chat; if one had that id, it "
                "ended or a server restart stopped it. stimma.tasks.list() shows the tasks there are."
            )
        return await run.snapshot()

    async def cancel(self, task_id: str, items: "Sequence[int] | None" = None) -> dict[str, Any]:
        """Cancel items of a background task, queued or generating.

        ``items`` is a list of item numbers from ``get()``. Leave it out to cancel
        everything left, including calls the code hasn't made yet. Finished items
        are kept. Cancelled calls are left out of their gather's results, so the
        task's code carries on with what did finish. Returns the task afterwards.
        """
        from .background import get_run
        run = get_run(self._sdk.chat_id, task_id)
        if run is None:
            raise ValueError(
                f"No background task {task_id!r} is running in this chat; if one had that id, it "
                "ended or a server restart stopped it. stimma.tasks.list() shows the tasks there are."
            )
        await run.control.cancel(list(items) if items is not None else None)
        return await run.snapshot()

    async def workers(self, tool) -> int:
        """How many workers keep ``tool``'s GPUs busy in an open-ended run.

        Its capacity plus one waiting call per GPU, so when the GPUs finish
        together each already has its next job.
        """
        return 2 * await self.capacity(tool)

    async def run_time(self, tool, recent: int = 20, **settings) -> dict[str, Any]:
        """How long ``tool`` takes per call on this install, from its recent runs.

        Pass the settings you plan as keywords (``duration=5``, ``width=960``,
        ``height=544``, any of the tool's parameters) and the figures come from
        its recent runs with those settings. Returns ``typical_s`` (the median,
        seconds), ``fastest_s``, ``slowest_s``, ``runs`` (how many it's based on)
        and ``recent``: each run's seconds with its size settings (duration,
        frames, width, height), newest first. When no recent run used the
        settings you passed, the figures cover all its recent runs and ``note``
        says so; scale from the settings listed in ``recent``. A tool with no
        runs from its own provider uses the same tool's runs from another, and
        says so in ``note``. Times are per call; calls beyond ``capacity(tool)``
        wait in the queue. With no history, ``typical_s`` is None and ``note``
        says so: estimate from a similar tool, or say the time is unknown until
        the first call finishes.
        """
        tool_id = tool if isinstance(tool, str) else getattr(tool, "tool_id", None)
        if not tool_id:
            raise ValueError("Pass a tool function from stimma.tools, or a tool id.")
        from sqlalchemy import select
        from database import GenerationJob, MediaItem

        recent = max(1, int(recent))
        # Scan further back when filtering on settings, so a match a few runs
        # back is still found.
        scan = recent * 3 if not settings else max(recent * 3, 200)

        async def finished(match):
            return (await self._sdk.session.execute(
                select(MediaItem.generation_metadata)
                .join(GenerationJob, GenerationJob.result_media_id == MediaItem.id)
                .where(match, GenerationJob.status == "completed")
                .order_by(GenerationJob.completed_at.desc(), GenerationJob.id.desc())
                .limit(scan)
            )).scalars().all()

        rows = await finished(GenerationJob.tool_id == tool_id)
        elsewhere = False
        if not rows and ":" in tool_id:
            # The same tool served by another provider (another GPU box) runs alike.
            rows = await finished(GenerationJob.tool_id.like("%:" + tool_id.rsplit(":", 1)[1]))
            elsewhere = bool(rows)

        def same(planned, used) -> bool:
            if used is None:
                return False
            try:
                return abs(float(planned) - float(used)) < 1e-6
            except (TypeError, ValueError):
                return str(planned) == str(used)

        size_keys = ("duration", "frames", "num_frames", "length", "width", "height")
        runs, matching = [], []
        for meta in rows:
            try:
                meta = json.loads(meta) if isinstance(meta, str) else (meta or {})
            except (TypeError, ValueError):
                continue
            params = meta.get("parameters") or {}
            seconds = meta.get("generation_time") or params.get("generation_time")
            try:
                seconds = float(seconds)
            except (TypeError, ValueError):
                continue
            if seconds <= 0:
                continue
            run = {"seconds": round(seconds, 1)}
            for key in (*size_keys, *(k for k in settings if k not in size_keys)):
                if params.get(key) is not None:
                    run[key] = params[key]
            if len(runs) < recent:
                runs.append(run)
            if settings and len(matching) < recent and all(same(v, params.get(k)) for k, v in settings.items()):
                matching.append(run)
            if len(runs) >= recent and (not settings or len(matching) >= recent):
                break
        if not runs:
            return {"tool": tool_id, "typical_s": None, "runs": 0,
                    "note": "No finished runs of this tool on this install yet, so there's no time to go on."}
        notes = []
        if settings and matching:
            runs = matching
        elif settings:
            planned = ", ".join(f"{k}={v!r}" for k, v in settings.items())
            notes.append(f"No recent run used {planned}, so these figures cover all its recent runs; "
                         "scale from the settings listed in recent.")
        if elsewhere:
            notes.append("No runs from this provider yet; these are the same tool's runs from another one.")
        times = sorted(r["seconds"] for r in runs)
        out = {"tool": tool_id, "typical_s": round(statistics.median(times), 1),
               "fastest_s": times[0], "slowest_s": times[-1], "runs": len(runs), "recent": runs[:5]}
        if settings:
            out["matched_settings"] = bool(matching)
        if notes:
            out["note"] = " ".join(notes)
        return out

    async def capacity(self, tool) -> int:
        """How many calls of ``tool`` generate at the same time; more wait in its queue.

        ``tool`` is a tool function from ``stimma.tools`` or its id.
        """
        tool_id = tool if isinstance(tool, str) else getattr(tool, "tool_id", None)
        if not tool_id:
            raise ValueError("Pass a tool function from stimma.tools, or a tool id.")
        from backend_registry import get_backend_registry
        backends = await get_backend_registry().list_backends()
        from providers.jsonrpc_manager import _get_backend_name
        from providers.registry import ProviderRegistry
        found = ProviderRegistry.get_instance().get_tool(tool_id)
        if found is None:
            return 1
        state = backends.get(_get_backend_name(found[0].provider_id))
        if state is None or not state.get("max_concurrent"):
            return 1
        return max(1, int(state["max_concurrent"]))


class StimmaTimersAPI:
    """``stimma.timers``: wake yourself up later.

    You only act when something speaks to you. A timer does that: when it
    fires, a ``<timer>`` message with your note starts a new turn (or reaches
    the one running). Use one to check back on long work, or to keep going on a
    task the user asked you to run for hours: a repeating timer brings you back
    every few minutes until you cancel it. Timers survive a server restart.
    The user's Stop ends them.
    """

    def __init__(self, sdk: "StimmaSDK"):
        self._sdk = sdk
        self._began = time.monotonic()

    async def set(self, minutes: float, note: str, repeat: bool = False) -> dict[str, Any]:
        """Fire in ``minutes`` (1 to 10080), or every ``minutes`` with ``repeat=True``.

        ``note`` is what you'll read when it fires; it's all you'll have to go
        on, so say what to do next, the overall goal, and how long the user
        wants it to run (e.g. "until 7 AM"). Returns the timer: ``id``
        ("timer-3"), ``next_fires_at`` and the rest.
        """
        from .timers import create_timer, describe, stopped_since
        if stopped_since(self._sdk.chat_id, self._began):
            raise RuntimeError("The user pressed Stop after this code started, so no timer was set.")
        created: dict = {}
        try:
            timer = await create_timer(self._sdk.session, self._sdk.chat_id, minutes=minutes, note=note,
                                       repeat=repeat, created=created)
        finally:
            # Stop records its time before it ends the chat's timers, so a Stop
            # that swept while this insert waited on the database shows up here,
            # even when Stop also cancelled this code mid-call.
            if "id" in created and stopped_since(self._sdk.chat_id, self._began):
                from .timers import end_timer_after_stop
                await asyncio.shield(end_timer_after_stop(self._sdk.chat_id, created["id"]))
        if stopped_since(self._sdk.chat_id, self._began):
            raise RuntimeError("The user pressed Stop after this code started, so no timer was set.")
        return describe(timer)

    async def list(self) -> list[dict[str, Any]]:
        """This chat's active timers: id, note, repeats, next_fires_at, fires_in."""
        from .timers import describe, list_timers
        return [describe(t) for t in await list_timers(self._sdk.session, self._sdk.chat_id)]

    async def cancel(self, timer_id: "str | None" = None) -> list[str]:
        """Cancel a timer by id ("timer-3"), or all of this chat's timers when left out.

        Returns the ids cancelled.
        """
        from .timers import end_timers, parse_ref, timer_ref
        tid = parse_ref(timer_id) if timer_id is not None else None
        ended = await end_timers(self._sdk.session, self._sdk.chat_id, timer_id=tid)
        if tid is not None and not ended:
            raise ValueError(f"No active timer {timer_id!r} in this chat; stimma.timers.list() shows them.")
        return [timer_ref(t.id) for t in ended]


class _CardScope:
    """``with stimma.batch(...)`` / ``with stimma.stream(...)``: calls made inside
    (and in tasks started inside) land in one result card."""

    def __init__(self, sdk: "StimmaSDK", card):
        self._sdk = sdk
        self.card = card
        self._token = None

    def __enter__(self):
        from .result_cards import current_card
        self._sdk._cards.append(self.card)
        self._token = current_card.set((self.card, None))
        return self.card

    def __exit__(self, exc_type, exc, tb):
        from .result_cards import current_card
        current_card.reset(self._token)
        self.card.finish("completed" if exc_type is None else "cancelled")
        return False

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, exc_type, exc, tb):
        return self.__exit__(exc_type, exc, tb)


# Rows or columns of a sweep: header to cells, or pairs when the header is a dict.
SweepLines = (
    dict[str, Sequence["ToolResult | int"]]
    | Sequence[tuple["str | dict[str, Any]", Sequence["ToolResult | int"]]]
)


class StimmaSDK:
    # Sub-API namespaces reachable as ``stimma.<name>``. Declared here because
    # they are instance attributes, which introspection of the class cannot
    # see — the code linter reads this to know they exist. A namespace missing
    # from this map gets linted as "does not exist" and the agent believes it.
    NAMESPACES: dict[str, type] = {}
    # The run's stdout printer, set by run_code_in_sandbox, for SDK-side notes.
    _stdout_print = None

    def __init__(
        self,
        *,
        session: AsyncSession,
        chat_id: int,
        workspace_dir: Path,
        project_workspace_dir: Path | None,
        interrupt_checker,
        project_id: int | None = None,
        effective_model_slug: str | None = None,
        control: "Any | None" = None,  # background.RunControl
    ):
        self.session = session
        self.chat_id = chat_id
        # Per-call bookkeeping for stimma.tasks; every run has one so a run can
        # move to the background at any point.
        from .background import RunControl
        self._control = control if control is not None else RunControl()
        self.workspace_dir = Path(workspace_dir)
        self.project_workspace_dir = Path(project_workspace_dir) if project_workspace_dir else None
        self.interrupt_checker = interrupt_checker
        self.project_id = project_id if project_id is not None else infer_project_id_from_workspace_path(project_workspace_dir)
        self._effective_model_slug = effective_model_slug
        self.library = StimmaLibraryAPI(self)
        self.packages = StimmaPackagesAPI(self)
        self.tasks = StimmaTasksAPI(self)
        self.timers = StimmaTimersAPI(self)
        from .contact_sheet_sdk import StimmaContactSheetsAPI
        self.contact_sheets = StimmaContactSheetsAPI(self)
        from .draw_sdk import StimmaDrawAPI
        self.draw = StimmaDrawAPI(self)
        self.video = StimmaSDK.NAMESPACES["video"](self)  # experimental: productions/SEAMS.md
        self._display_lock = threading.Lock()
        self._pending_display_calls: list[dict[str, Any]] = []
        self._display_receipts: list[str] = []
        self._tool_results: list[ToolResult] = []
        self._tool_failures: list[dict[str, Any]] = []
        self._tool_cancellations: list[dict[str, Any]] = []
        self._source_tracking = None
        self._unsourced_noted: set[str] = set()
        self._shown_media_ids: list[int] = []
        self._shown_labels: list[str] = []  # "path→media_id" / "media_id" per shown item, for the result receipt
        # (title, role) -> the card this run showed it in; later shows with the
        # same title grow that card.
        self._show_cards: dict[tuple[str, str], int] = {}
        self._progress_trackers: list[ProgressTracker] = []
        # This run's result cards (result_cards.py), and the one plain gathers
        # share, so a loop of batches grows one card.
        self._cards: list = []
        self._auto_card = None
        # Per-run STP tool permission decisions (tool_id -> allowed). Populated by
        # the in-run permission gate so repeat calls in this run don't re-prompt.
        self._tool_perm_cache: dict[str, bool] = {}

    def _fresh_session_maker(self):
        """Return an async session factory bound to the same DB as ``self.session``."""
        control = getattr(self, "_control", None)
        if control is not None and control.session_maker is not None:
            return control.session_maker
        session = getattr(self, "session", None)
        bind = getattr(session, "bind", None)
        if isinstance(session, AsyncSession) and bind is not None:
            from sqlalchemy.ext.asyncio import async_sessionmaker
            return async_sessionmaker(bind, expire_on_commit=False)
        from database_registry import get_database_registry
        return get_database_registry().get_database(get_current_profile()).async_session_maker

    @property
    def has_project_workspace(self) -> bool:
        return self.project_workspace_dir is not None

    def project_path(self, *parts: str) -> Path:
        """Resolve a path inside the shared project workspace."""
        if self.project_workspace_dir is None:
            raise RuntimeError("No shared project workspace is available for this chat")
        return self.project_workspace_dir.joinpath(*parts)

    def adjust(self, image, **kwargs) -> Image.Image:
        """Apply image adjustments, filters, and effects. Sync — no await needed."""
        if isinstance(image, (str, Path)):
            from utils.image_ops import open_oriented
            image = open_oriented(self._resolve_path(image))
        elif not isinstance(image, Image.Image):
            raise TypeError(f"Expected PIL Image or path, got {type(image).__name__}")
        from .image_adjust import adjust as _adjust
        return _adjust(image, **kwargs)

    @property
    def filters(self) -> list[str]:
        """List of available filter preset names."""
        from .image_adjust import FILTER_NAMES
        return list(FILTER_NAMES)

    async def rasterize_svg(
        self,
        svg,
        *,
        width: int | None = None,
        height: int | None = None,
        out=None,
    ):
        """Rasterize an SVG to a PIL Image (or write a PNG when ``out`` is given).

        ``svg`` is a workspace path or SVG markup. ``width``/``height`` default to
        the document's own size; passing one derives the other from the aspect
        ratio.

        This is the renderer behind thumbnails, `view_image`, PNG export and the
        icon bundles — a real browser engine. Use it rather than shelling out to
        `rsvg-convert`, `inkscape` or `magick`: those are not installed on users'
        machines, and even where they are, they rasterize differently from what
        the app will actually ship, so you would be checking your work against
        something other than the deliverable.
        """
        from utils.svg_doc import intrinsic_size, parse_svg
        from utils.document_render import render_svg_document

        from .file_sources import embedded_keys, keys_of, note_written
        from .source_tags import tag

        text = str(svg)
        if "<svg" not in text:
            svg_path = self._resolve_path(text)
            if not svg_path.is_file():
                raise FileNotFoundError(f"SVG not found in workspace: {text}")
            text = svg_path.read_text(encoding="utf-8-sig")
            made_from = await keys_of(self.workspace_dir, svg_path)
        else:
            made_from = embedded_keys(text)

        native_w, native_h = intrinsic_size(parse_svg(text))
        if width and not height:
            height = max(1, round(width * native_h / native_w))
        elif height and not width:
            width = max(1, round(height * native_w / native_h))
        elif not width and not height:
            width, height = native_w, native_h

        width, height = int(width), int(height)
        png_bytes = await render_svg_document(
            text,
            width,
            height,
            queue_timeout_s=30.0,
        )

        # The renderer supersamples (2x device pixel ratio) for edge quality, so
        # the raw PNG is larger than what was asked for. Downsample to the
        # requested size: `width=16` has to mean 16 pixels, since checking a mark
        # at icon size is the whole point of asking for one.
        img = Image.open(io.BytesIO(png_bytes))
        img.load()
        if img.mode != "RGBA":
            img = img.convert("RGBA")
        if img.size != (width, height):
            img = img.resize((width, height), Image.LANCZOS)

        # A document that parses but draws nothing is the characteristic SVG
        # failure, and it is silent — `create_svg` refuses to save one, so this
        # path should not hand one back without a word either.
        if img.getbbox() is None or img.getchannel("A").getextrema()[1] == 0:
            print(
                "[rasterize_svg] warning: the document rendered completely empty. "
                "Usual causes: the viewBox does not contain the geometry, shapes "
                "fall outside it, fill/stroke are unset, or a <clipPath>/<mask> "
                "references something that is not a shape (a <use> pointing at a "
                "<g> clips to nothing)."
            )

        if out is not None:
            out_path = self._resolve_path(str(out))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path, "PNG", optimize=True)
            note_written(self.workspace_dir, out_path, made_from)
            return out_path

        return tag(img, made_from)

    async def export_layout_html(self, layout: str | Path | int, *, out: str | Path) -> Path:
        """Export editable HTML with bundled images and fonts embedded.

        Uses the app's HTML exporter. Keeps the authored canvas and print CSS;
        the resulting file works independently of workspace or bundle paths.
        """
        from utils.local_render import inline_bundle_html

        bundle = await self._resolve_media_or_path(layout)
        if not bundle.is_dir() or not (bundle / "index.html").is_file():
            raise ValueError("export_layout_html needs a layout bundle path or layout media id")
        html = await asyncio.to_thread(inline_bundle_html, bundle)
        path = self._resolve_path(str(out))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")
        from .file_sources import keys_of, note_written
        note_written(self.workspace_dir, path, await keys_of(self.workspace_dir, layout if isinstance(layout, int) else bundle))
        return path

    async def rasterize_layout(self, layout: str | Path | int, *, out=None, dpi: float | None = None):
        """Render an existing layout bundle at its authored canvas size.

        Accepts a workspace bundle path or library media id. Returns a PIL
        image, or a PNG path when ``out`` is supplied. Uses the same browser
        renderer as layout previews; it does not reflow or compose the layout.
        With dpi, render at dpi/96 times the CSS canvas and write PNG density
        metadata. Author physical layouts at 96 CSS pixels per inch.
        """
        from utils.document_render import render_layout_bundle

        if dpi is not None and (isinstance(dpi, bool) or not isinstance(dpi, (int, float))
                                or not math.isfinite(dpi) or not 10 <= dpi <= 384):
            raise ValueError("dpi must be a finite number from 10 to 384; CSS uses 96 pixels per inch")
        scale = dpi / 96 if dpi is not None else 1
        render_options = {"dpr": scale} if dpi is not None else {}
        bundle = await self._resolve_media_or_path(layout)
        if not bundle.is_dir() or not (bundle / "index.html").is_file():
            raise ValueError("rasterize_layout needs a layout bundle path or layout media id")
        data, width, height = await render_layout_bundle(
            bundle, queue_timeout_s=30.0, render_timeout_s=60.0, **render_options,
        )
        img = Image.open(io.BytesIO(data)).convert("RGBA")
        # Browser rendering supersamples; a 1200×630 artboard must export at
        # 1200×630, including when the bundle's height was measured as auto.
        output_size = (round(width * scale), round(height * scale))
        if img.size != output_size:
            img = img.resize(output_size, Image.Resampling.LANCZOS)
        if dpi is not None:
            img.info["dpi"] = (dpi, dpi)
        from .file_sources import keys_of, note_written
        from .source_tags import tag
        made_from = await keys_of(self.workspace_dir, layout if isinstance(layout, int) else bundle)
        if out is not None:
            out_path = self._resolve_path(out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path, "PNG", optimize=True, **({"dpi": (dpi, dpi)} if dpi is not None else {}))
            note_written(self.workspace_dir, out_path, made_from)
            return out_path
        return tag(img, made_from)

    async def join_video(self, segments, out="joined.mp4") -> dict:
        """Frame-accurate trim/concat with automatic companion coverage preservation.

        Segments are paths, ToolResults, or {media_id/path, trim_head, trim_tail,
        overlap} records. Cuts are integer frame counts. No matching, scaling,
        crossfades or audio mixing. Returns an assembly report; save/show its out.
        """
        from video_join import join_video
        return await join_video(self, segments, out)

    async def ffmpeg(self, *args, timeout: float = 600.0, check: bool = True) -> AVToolResult:
        """Run ffmpeg in the chat workspace (concat, trim, remux, extract frames...).

        Accepts a single list or flat string args; paths must stay inside the
        workspace. Raises on nonzero exit unless check=False.
        """
        return await self._run_av_tool("ffmpeg", args, timeout=timeout, check=check)

    async def record_sources(self, out, inputs, based_on=None) -> list[int]:
        """Note that the workspace file ``out`` was made from ``inputs``, in order.

        For files whose sources can't be seen: built from raw frames or bytes,
        by an encoder of your own, or by a script run in bash. Works after
        saving too: it completes the saved item. Inputs are
        workspace paths, ToolResults or library media ids; a path resolves to
        its library item, or to the sources already recorded for it. Showing or
        saving ``out`` then lists them in its history. ``based_on`` (one of the
        inputs) names the one ``out`` is a changed version of, when there are
        several. Returns the media ids recorded.
        """
        from sqlalchemy.ext.asyncio import async_sessionmaker
        from .file_sources import complete_saved_items, note_written, record_sources, sources_for_files

        out_path = self._resolve_path(self._contain_av_token("record_sources", os.fspath(out)))
        if not out_path.is_file():
            raise FileNotFoundError(f"record_sources: {out} is not a file in the workspace")
        items = [inputs] if isinstance(inputs, (str, os.PathLike, int, ToolResult)) else list(inputs)
        ids: list[int] = []
        async with async_sessionmaker(self.session.bind, expire_on_commit=False)() as own:
            for item in items:
                if isinstance(item, bool):
                    raise TypeError("record_sources inputs are paths, ToolResults or media ids")
                if isinstance(item, int):
                    ids.append(item)
                elif isinstance(item, ToolResult) and item.media_id is not None:
                    ids.append(item.media_id)
                else:
                    path = item.path if isinstance(item, ToolResult) else item
                    if not isinstance(path, (str, os.PathLike)):
                        raise TypeError("record_sources inputs are paths, ToolResults or media ids")
                    resolved = self._resolve_path(self._contain_av_token("record_sources", os.fspath(path)))
                    ids.extend(await sources_for_files(own, self.workspace_dir, [resolved]))
            base_ids: list[int] = []
            if isinstance(based_on, ToolResult) and based_on.media_id is not None:
                base_ids = [based_on.media_id]
            elif isinstance(based_on, int) and not isinstance(based_on, bool):
                base_ids = [based_on]
            elif based_on is not None:
                base_path = based_on.path if isinstance(based_on, ToolResult) else based_on
                if not isinstance(base_path, (str, os.PathLike)):
                    raise TypeError("record_sources based_on is a path, ToolResult or media id")
                resolved = self._resolve_path(self._contain_av_token("record_sources", os.fspath(base_path)))
                base_ids = await sources_for_files(own, self.workspace_dir, [resolved])
        ids = list(dict.fromkeys(ids))
        base = base_ids[0] if len(base_ids) == 1 else None
        if base is not None and base not in ids:
            ids.insert(0, base)
        await record_sources(self.workspace_dir, [out_path], ids, base=base)
        if not ids:
            note_written(self.workspace_dir, out_path, [])
        else:
            async with async_sessionmaker(self.session.bind, expire_on_commit=False)() as own:
                await complete_saved_items(own, self.workspace_dir, out_path)
        return ids

    async def ffprobe(self, *args, timeout: float = 120.0, check: bool = True) -> AVToolResult:
        """Run ffprobe in the chat workspace to inspect media files."""
        return await self._run_av_tool("ffprobe", args, timeout=timeout, check=check)

    def _contain_av_token(self, tool: str, token: str) -> str:
        """Enforce the workspace jail on a single argv token.

        Flags and filter expressions pass through untouched; anything shaped
        like a path escape (absolute path outside the jail, ``~``, ``..``)
        raises with the boundary named.
        """
        boundary_msg = (
            f"{tool} in run_code can only touch files inside the chat workspace"
            " (and shared project workspace). Use workspace-relative paths;"
            " library media is already copied into the workspace."
        )
        if token.startswith("~") or re.match(r"^[A-Za-z]:[\\/]", token):
            raise PermissionError(f"{boundary_msg} Got {token!r}.")
        if token.startswith("/"):
            resolved = Path(token).resolve()
            roots = [self.workspace_dir.resolve()]
            if self.project_workspace_dir is not None:
                roots.append(self.project_workspace_dir.resolve())
            if not any(root == resolved or root in resolved.parents for root in roots):
                raise PermissionError(f"{boundary_msg} Got {token!r}.")
            return token
        normalized = token.replace("\\", "/")
        if (
            normalized == ".."
            or normalized.startswith("../")
            or normalized.endswith("/..")
            or "/../" in normalized
        ):
            raise PermissionError(f"{boundary_msg} Got {token!r}.")
        return token

    async def _run_av_tool(
        self, tool: str, args: tuple, *, timeout: float, check: bool
    ) -> AVToolResult:
        import shlex
        import shutil

        # Accept ffmpeg(["-y", ...]), ffmpeg("-y", "-i", path, ...), or one
        # command string; normalize everything (Path, int knobs) to str.
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            raw = list(args[0])
        elif len(args) == 1 and isinstance(args[0], str) and any(c.isspace() for c in args[0]):
            raw = shlex.split(args[0])
        else:
            raw = list(args)
        argv = [self._contain_av_token(tool, os.fspath(a) if isinstance(a, os.PathLike) else str(a)) for a in raw]
        # The leading program name is implicit; tolerate agents passing it anyway.
        if argv and argv[0] in ("ffmpeg", "ffprobe"):
            argv = argv[1:]

        exe = shutil.which(tool)
        if exe is None:
            raise RuntimeError(f"{tool} is not installed on this machine.")

        trace = None
        if tool == "ffmpeg":
            # Note which library media go into each file written, so a later
            # library save of it inherits them (file_sources).
            from .file_sources import FfmpegTrace
            trace = await asyncio.to_thread(FfmpegTrace, argv, Path(self.workspace_dir))

        # Filters, playlists and protocols can name files the argument check above
        # can't see, so the system keeps Stimma's own files out of reach too.
        from .shell_confinement import confined_command, program_environment
        command = await asyncio.to_thread(
            confined_command, [exe, *argv], self.workspace_dir, self.project_workspace_dir, required=False)
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(self.workspace_dir),
            env=program_environment(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError(f"{tool} timed out after {timeout:.0f}s: {' '.join(argv)}")
        except asyncio.CancelledError:
            proc.kill()
            raise

        result = AVToolResult(
            args=[tool, *argv],
            returncode=proc.returncode or 0,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
        )
        if check and result.returncode != 0:
            raise RuntimeError(
                f"{tool} exited {result.returncode}: {' '.join(argv)}\n"
                f"{result.stderr[-2000:]}"
            )
        if trace is not None and result.returncode == 0:
            from .file_sources import trace_ffmpeg_result
            await trace_ffmpeg_result(self.workspace_dir, trace)
        return result

    async def detect_faces(
        self, target: Any = None, *, media_id: int | None = None,
        wait: bool = True, timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Faces in an image, most confident first, with bbox, area and embedding.

        ``media_id``, ``wait`` and ``timeout`` are accepted because saved scripts
        and skills written for the older version pass them. The last two do nothing.
        """
        from . import embeddings
        return await embeddings.detect_faces(self, media_id if target is None else target)

    async def transcript(self, target: Any) -> dict[str, Any]:
        """What is said in an audio or video file, with a time for each word."""
        from . import speech
        return await speech.transcript(self, target)

    async def face_similarity(self, a: Any, b: Any) -> dict[str, Any]:
        """Identity similarity between two faces (media id, face, or workspace path)."""
        from . import embeddings
        return await embeddings.face_similarity(self, a, b)

    async def find_faces_like(
        self, ref: Any, *, limit: int = 50, min_similarity: float | None = None
    ) -> dict[str, Any]:
        """Library faces that look like the same person as ``ref``."""
        from . import embeddings
        return await embeddings.find_faces_like(self, ref, limit=limit, min_similarity=min_similarity)

    async def clip_embedding(self, target: Any) -> dict[str, Any]:
        """CLIP vector for a media id, workspace image path, or text."""
        from . import embeddings
        return await embeddings.clip_embedding(self, target)

    async def clip_similarity(self, a: Any, b: Any) -> dict[str, Any]:
        """CLIP cosine similarity between any mix of media ids, paths and text."""
        from . import embeddings
        return await embeddings.clip_similarity(self, a, b)

    async def find_similar(
        self, ref: Any, *, limit: int = 50, min_similarity: float | None = None
    ) -> dict[str, Any]:
        """Library images visually or semantically similar to ``ref`` (CLIP)."""
        from . import embeddings
        return await embeddings.find_similar(self, ref, limit=limit, min_similarity=min_similarity)

    async def pairwise_similarity(self, targets: Sequence[Any], *, kind: str = "clip") -> dict[str, Any]:
        """N×N similarity matrix over targets, by CLIP or face identity."""
        from . import embeddings
        return await embeddings.pairwise_similarity(self, targets, kind=kind)

    async def preprocess_controlnet(
        self,
        media_id: int,
        preprocessor: str,
        params: dict[str, Any] | None = None,
    ) -> ControlNetInput:
        """Preprocess an image for controlnet workflows (edge detection, depth, pose, etc.)."""
        from .tools.preprocess_controlnet import execute_preprocess_controlnet

        result = await execute_preprocess_controlnet(
            media_id=media_id,
            preprocessor=preprocessor,
            params=params,
            session=self.session,
            workspace_dir=self.workspace_dir,
        )
        from .file_sources import note_written
        await asyncio.to_thread(note_written, self.workspace_dir, Path(result["preprocessed_path"]), [media_id])
        return ControlNetInput(
            preprocessed_path=result["preprocessed_path"],
            original_media_id=result["original_media_id"],
            preprocessor=result["preprocessor"],
            preprocessor_params=result["preprocessor_params"],
            width=result["width"],
            height=result["height"],
        )

    async def _dispatch_tool(self, tool_id: str, _params_dict: dict | None = None, _task_type: str | None = None, **kwargs) -> ToolResult:
        # Internal tool dispatch. This is NOT the public surface: the agent calls
        # tools via `from stimma.tools.<task> import <tool>; await <tool>(...)`,
        # whose bindings (tool_fs.build_tools_namespace) route here. Kept private
        # so there is exactly one public way to call a tool.
        if _params_dict is not None:
            if not isinstance(_params_dict, dict):
                raise TypeError(
                    f"tool params must be a dict, got {type(_params_dict).__name__}. "
                    'Pass flat keyword args: await some_tool(prompt="...", width=1024)'
                )
            for k, v in _params_dict.items():
                kwargs.setdefault(k, v)

        # Accept tool-call style nested dicts as a convenience fallback
        if "inputs" in kwargs and isinstance(kwargs["inputs"], dict):
            nested_inputs = kwargs.pop("inputs")
            for k, v in nested_inputs.items():
                kwargs.setdefault(k, v)
        if "parameters" in kwargs and isinstance(kwargs["parameters"], dict):
            nested_params = kwargs.pop("parameters")
            for k, v in nested_params.items():
                kwargs.setdefault(k, v)

        # ToolResult.path and pathlib-generated workspace paths are natural
        # media references. Normalize them before the permission and STP JSON
        # boundaries; execute_call_tool's existing path resolver will resolve or
        # import them to library media IDs just like ordinary string paths.
        kwargs = _json_safe_pathlikes(kwargs)

        # How the prompt goes out: enhance_prompt plus vary / keep_choices / draw_seed
        # (prompt_handling.py). Not tool knobs, so they never reach the gate or the tool.
        from .tools.call_tool import _coerce_enhance_flag
        from .prompt_handling import request_from
        explicit_enhance = kwargs.get("enhance_prompt")
        prompt_request = request_from(kwargs, _coerce_enhance_flag(kwargs.pop("enhance_prompt", None)))

        # Permission gate: on first use of a tool in this chat, block on the user's
        # approval card before doing any work; a persisted/cached deny raises here.
        # In-process block (no turn replay) — see tool_permission_gate for why.
        # Sessions for the gate come from this run's own engine, never the global
        # profile registry: gather branches gate concurrently and must not share
        # self.session, and the registry doesn't exist in every environment.
        from sqlalchemy.ext.asyncio import async_sessionmaker as _async_sessionmaker
        from .tool_permission_gate import ensure_tool_permission
        await ensure_tool_permission(
            chat_id=self.chat_id,
            tool_id=tool_id,
            kwargs=kwargs,
            task_type=_task_type,
            run_cache=self._tool_perm_cache,
            session_maker=_async_sessionmaker(self.session.bind, expire_on_commit=False),
        )

        # `params_from`: seed this call from a prior library item's recorded
        # generation parameters, then let anything the caller passed win.
        params_from = kwargs.pop("params_from", None)
        explicit_keys = set(kwargs)
        if params_from is not None:
            from .tools.library import resolve_params_from
            # Every gather() branch reaches this at t=0, so use a fresh,
            # short-lived session rather than the shared SDK session.
            async with self._fresh_session_maker()() as params_session:
                kwargs = await resolve_params_from(params_session, tool_id, params_from, kwargs)
                # Varying an image that was itself varied starts from its prompt as
                # written (and its detail level), so the rest of it really varies.
                # Without vary, reproduction stays exact on the same input image.
                if prompt_request.vary and "prompt" not in explicit_keys:
                    from .prompt_handling import source_prompt_for_vary
                    source = await source_prompt_for_vary(params_session, params_from)
                    if source:
                        kwargs["prompt"] = source["prompt"]
                        if explicit_enhance is None:
                            prompt_request.enhance = source["enhance"]
                # Onto a new input image (another start frame), a prompt rewritten for
                # the source's image would carry its people and place across: start
                # from the words as written and rewrite them against this image.
                elif "prompt" not in explicit_keys and "input_images" in explicit_keys:
                    from .prompt_handling import source_prompt_for_new_input
                    source = await source_prompt_for_new_input(
                        params_session, params_from, kwargs.get("input_images"))
                    if source:
                        kwargs["prompt"] = source["prompt"]
                        prompt_request.typed = source["typed"]
                        if explicit_enhance is None:
                            prompt_request.enhance = source["enhance"]

        # Unwrap ControlNetInput objects in input_images
        raw_images = kwargs.get("input_images", [])
        if isinstance(raw_images, list):
            resolved_images = []
            original_paths = []
            preprocessors = []
            preprocessor_params = []
            has_controlnet = False
            for img in raw_images:
                if isinstance(img, ControlNetInput):
                    has_controlnet = True
                    resolved_images.append(img.preprocessed_path)
                    original_paths.append(img.original_media_id)
                    preprocessors.append(img.preprocessor)
                    preprocessor_params.append(img.preprocessor_params)
                else:
                    resolved_images.append(img)
                    original_paths.append(None)
                    preprocessors.append(None)
                    preprocessor_params.append(None)
            if has_controlnet:
                kwargs["input_images"] = resolved_images
                kwargs["_original_input_paths"] = original_paths
                kwargs["_input_preprocessors"] = preprocessors
                kwargs["_input_preprocessor_params"] = preprocessor_params

        from mcp_server.jobs import check_execution
        check_execution()

        # Single STP parameter namespace — hand the flat kwargs straight through.
        parameters = dict(kwargs)
        prompt_val = parameters.get("prompt")
        prompt_for_record = prompt_val if isinstance(prompt_val, str) else None
        control = self._control
        call_item = control.begin_call(tool_id, prompt_for_record, _task_type)
        from .result_cards import current_card
        card_ctx = current_card.get()
        card_slot = card_ctx[0].begin(card_ctx[1], call_item, _task_type) if card_ctx else None

        def _on_inputs(inputs: list[dict]) -> None:
            call_item.inputs = inputs

        def _on_job_submitted(job_id: int) -> None:
            call_item.job_id = job_id
            call_item.state = "submitted"

        try:
            result = await execute_call_tool(
                tool_id=tool_id,
                parameters=parameters,
                task_type_override=_task_type,
                session=self.session,
                chat_id=self.chat_id,
                workspace_dir=self.workspace_dir,
                interrupt_checker=self.interrupt_checker,
                project_id=self.project_id,
                prompt_request=prompt_request,
                cancel_checker=lambda: control.should_cancel(call_item),
                on_job_submitted=_on_job_submitted,
                on_inputs=_on_inputs,
            )
        except BaseException as e:
            control.end_call(call_item, error=e)
            if card_slot is not None:
                card_ctx[0].failed(card_slot, e)
            if not isinstance(e, Exception):
                raise
            from .background import GenerationCancelled
            if isinstance(e, GenerationCancelled):
                self._tool_cancellations.append({"tool_id": tool_id, "prompt": prompt_for_record})
                raise
            self._tool_failures.append({
                "tool_id": tool_id,
                "prompt": prompt_for_record,
                "error": f"{type(e).__name__}: {e}",
            })
            raise
        control.end_call(call_item, media_id=result.get("media_id"), path=result.get("path"))
        for note in result.get("source_notes") or []:
            self._print_note(note)
        if card_slot is not None:
            if result.get("metadata_only") or result.get("media_id") is None:
                # A data tool (detections, captions) makes nothing to show.
                card_slot.status = "empty"
                card_ctx[0].dirty = True
            else:
                card_ctx[0].done(card_slot, result.get("media_id"), result.get("path"))
        if result.get("metadata_only"):
            # Data tool (e.g. detect-objects): no media output — hand the raw
            # result dict (detections, image_size, ...) straight back.
            return {k: v for k, v in result.items() if k != "metadata_only"}
        tool_result = ToolResult(
            path=Path(result["path"]),
            width=result.get("width"),
            height=result.get("height"),
            seed=result.get("seed"),
            tool_name=result.get("tool_id"),
            parameters=result.get("parameters") or {},
            duration_ms=result.get("duration_ms") or 0,
            media_id=result.get("media_id"),
            task_type=result.get("task_type"),
            input_media_ids=list(result.get("input_media_ids") or []),
            prompt=prompt_for_record,
            sent_prompt=result.get("sent_prompt"),
            choices=result.get("choices"),
            draw_seed=result.get("draw_seed"),
        )
        if result.get("prompt_note"):
            # The SDK's own print goes to the server log; route it to the run's stdout.
            (self._stdout_print or print)(
                f"[{tool_id}] {result['prompt_note']} See .sent_prompt on the result."
            )
        if result.get("shape_note"):
            (self._stdout_print or print)(f"[{tool_id}] {result['shape_note']}")
        if result.get("input_note"):
            (self._stdout_print or print)(f"[{tool_id}] {result['input_note']}")
        self._tool_results.append(tool_result)
        if tool_result.media_id is not None:
            # Auto-add preview to any active progress tracker
            for tracker in self._progress_trackers:
                if not tracker._completed:
                    tracker._add_preview(tool_result.media_id)
        return tool_result

    async def _gather(
        self,
        *coros,
        max_concurrent: int = 10,
        desc: str | None = None,
        return_exceptions: bool = False,
    ) -> list:
        """Internal: run coroutines with concurrency limit and progress.

        Called by the patched asyncio.gather in the sandbox.
        """
        if not coros:
            return []

        # A batch gets one result card with a slot per branch, filled in place
        # (result_cards.py). Inside an explicit stimma.batch/stream, or inside
        # another gather's branch, calls belong to that card instead.
        from .result_cards import ResultCard, current_card
        card = None
        branch_base = 0
        if current_card.get() is None and len(coros) > 1:
            reuse = self._auto_card
            if reuse is not None and reuse.status != "in_progress":
                # Batch after batch (a loop that keeps generating): one card
                # that grows, and with no end in sight it has no count.
                card = reuse
                fresh = card.reopen(len(coros))
            else:
                card = ResultCard(title=desc, total=len(coros))
                fresh = card.slots
                self._cards.append(card)
                self._auto_card = card
            branch_base = len(card._branch_slot)
            card.bind_branches(fresh, branch_base)

        sem = asyncio.Semaphore(max_concurrent)
        from .background import GenerationCancelled
        control = self._control
        cancelled_marker = object()
        control.waiting += len(coros)

        async def _limited(idx, coro):
            card_token = current_card.set((card, branch_base + idx)) if card is not None else None
            entered = False
            try:
                async with sem:
                    entered = True
                    control.waiting -= 1
                    try:
                        result = await coro
                    except GenerationCancelled:
                        # Cancelled on purpose: leave it out of the results
                        # rather than failing the whole batch.
                        return cancelled_marker
                if card is not None and isinstance(result, ToolResult) and result.media_id is not None:
                    card.adopt(branch_base + idx, result.media_id, str(result.path))
                return result
            finally:
                if not entered:
                    control.waiting -= 1
                    if asyncio.iscoroutine(coro):
                        coro.close()
                if card_token is not None:
                    current_card.reset(card_token)

        tasks = [_limited(i, c) for i, c in enumerate(coros)]

        try:
            results = await asyncio.gather(*tasks, return_exceptions=return_exceptions)
        finally:
            if card is not None:
                card.finish_batch()
                if card is self._auto_card:
                    card.status = "complete"

        # asyncio.gather preserves request order, including exception positions.
        kept = [r for r in results if r is not cancelled_marker]
        if len(kept) != len(results):
            (self._stdout_print or print)(
                f"[gather] {len(results) - len(kept)} cancelled call(s) are left out of the results."
            )
        return kept

    @property
    def state(self):
        """Chat-local JSON snapshots. Assign the key again after editing a value."""
        from .working_state import WorkingState

        return WorkingState(self.workspace_dir)

    async def recall(self, match: str | int | None = None, *, limit: int = 12, offset: int = 0):
        """List this chat's Python runs by label, or recover one run's output by id."""
        from .working_state import recall

        return await recall(self.session, self.chat_id, match, limit=limit, offset=offset)

    def help(self, topic: str | None = None) -> str:
        """The SDK's manual: topics, then exact calls for one (sync)."""
        from .sdk_help import get_sdk_method_help, get_sdk_overview

        if topic is None or not str(topic).strip():
            return get_sdk_overview()
        return get_sdk_method_help(str(topic))

    def show(
        self,
        item: ToolResult | str | Path | int | Iterable[ToolResult | str | Path | int] | None = None,
        *,
        role: str,
        title: str | None = None,
        media_id: int | None = None,
        media_ids: list[int] | None = None,
        path: str | None = None,
        paths: list[str] | None = None,
        revises: int | None = None,
        artifact: bool = False,
        revision_note: str | None = None,
        parent_revision: int | None = None,
    ):
        if role not in {"intermediate", "final"}:
            raise ValueError("show role must be 'intermediate' or 'final'")
        # Accept keyword-arg style (from tool-call API confusion)
        if item is None:
            items: list[ToolResult | str | Path | int] = []
            if media_id is not None:
                items.append(media_id)
            if media_ids:
                items.extend(media_ids)
            if path:
                items.append(path)
            if paths:
                items.extend(paths)
            if not items:
                return
            item = items if len(items) > 1 else items[0]
        if isinstance(item, (list, tuple)) and not item:
            # e.g. a batch whose calls were all cancelled: nothing to show.
            return
        norm_paths, norm_media_ids = self._normalize_show_inputs(item)
        with self._display_lock:
            self._pending_display_calls.append({
                "media_ids": norm_media_ids or None,
                "paths": norm_paths or None,
                "title": title,
                "role": role,
                "revision": {k: v for k, v in {"revises": revises, "artifact": artifact,
                    "revision_note": revision_note, "parent_revision": parent_revision}.items()
                    if v is not None and v is not False},
            })

    def show_grid(
        self,
        items: Iterable[ToolResult | str | Path | int],
        cols: int = 3,
        *,
        role: str,
        title: str | None = None,
    ):
        display_title = title or f"Grid ({cols} cols)"
        self.show(list(items), role=role, title=display_title)

    def progress(self, iterable_or_total=None, *, total=None, desc=None, title=None, message=None, **kwargs) -> ProgressTracker:
        """Create a progress tracker (tqdm-compatible, sync).

        Flexible first arg: int for total, or iterable to wrap.
          stimma.progress(10, title="Generating")       # manual mode
          stimma.progress(prompts, desc="Generating")    # iterable mode
        """
        iterable = None
        if isinstance(iterable_or_total, int):
            total = iterable_or_total
        elif iterable_or_total is not None:
            iterable = iterable_or_total
        return ProgressTracker(
            iterable=iterable,
            desc=title or desc or message,
            total=total,
            _chat_id=self.chat_id,
            _sdk=self,
            **kwargs,
        )

    async def _ensure_tracker_created(self, tracker: ProgressTracker) -> None:
        """Lazily create the DB record and broadcast initial state for a tracker.

        Uses a fresh session rather than self.session: the progress flush loop
        runs concurrently with the user's script (run_code drives both at once),
        and an AsyncSession does not allow concurrent operations.
        """
        if tracker._item_id is not None:
            return
        from database import ChatItem
        from utils.websocket import ws_manager

        display_data = tracker._build_state()["display_data"]
        chat_item = ChatItem(
            chat_id=self.chat_id,
            item_type="progress_display",
            item_metadata=json.dumps({"display_data": display_data}),
        )
        async with self._fresh_session_maker()() as session:
            session.add(chat_item)
            await session.commit()
            tracker._item_id = chat_item.id
            _live_progress_items.add((get_current_profile(), chat_item.id))
            item_dict = chat_item.to_dict()

        await ws_manager.broadcast("chat_item_created", {
            "chat_id": self.chat_id,
            "item": item_dict,
        })

    async def _persist_progress(self, tracker: ProgressTracker, display_data: dict) -> None:
        """Write a tracker's display state to its ChatItem in a fresh session.

        Progress must survive a reload or a server restart, so completed
        previews can't live only in WebSocket broadcasts.
        """
        from database import ChatItem
        from sqlalchemy import select

        async with self._fresh_session_maker()() as session:
            result = await session.execute(
                select(ChatItem).where(ChatItem.id == tracker._item_id)
            )
            chat_item = result.scalar_one_or_none()
            if chat_item:
                chat_item.item_metadata = json.dumps({"display_data": display_data})
                await session.commit()

    async def _flush_progress(self) -> None:
        """Flush pending progress updates to the DB and the frontend."""
        from utils.websocket import ws_manager

        await self._flush_cards()
        for tracker in self._progress_trackers:
            await self._ensure_tracker_created(tracker)
            pending = tracker._take_pending()
            if pending is None:
                continue
            await self._persist_progress(tracker, pending["display_data"])
            await ws_manager.broadcast("chat_item_updated", {
                "chat_id": self.chat_id,
                "item": {
                    "id": tracker._item_id,
                    "item_type": "progress_display",
                    "item_metadata": {"display_data": pending["display_data"]},
                },
            })

    async def _finalize_progress(self, reason: str = "completed") -> None:
        """Mark all trackers as done, persist final state to DB, broadcast.

        Uses a fresh session (see _ensure_tracker_created) — finalize can run
        while the user's script is still touching self.session concurrently.
        """
        from utils.websocket import ws_manager

        await self._flush_cards(finish=reason)

        for tracker in self._progress_trackers:
            await self._ensure_tracker_created(tracker)
            tracker._mark_completed(reason)
            state = tracker._take_pending()
            if state is None:
                _live_progress_items.discard((get_current_profile(), tracker._item_id))
                continue
            try:
                await self._persist_progress(tracker, state["display_data"])
            finally:
                _live_progress_items.discard((get_current_profile(), tracker._item_id))

            await ws_manager.broadcast("chat_item_updated", {
                "chat_id": self.chat_id,
                "item": {
                    "id": tracker._item_id,
                    "item_type": "progress_display",
                    "item_metadata": {"display_data": state["display_data"]},
                },
            })

    async def create_parameter_sweep(
        self,
        media_ids: Sequence[ToolResult | int],
        rows: int,
        cols: int,
        row_headers: Sequence[str | dict[str, Any]],
        col_headers: Sequence[str | dict[str, Any]],
        title: str,
        description: str = "",
    ) -> dict[str, Any]:
        """Create a parameter sweep grid from systematically varied images.

        Creates a .stimmagrid.json MediaItem. Final presentation promotes the
        grid as one Asset; bare intermediate cells stay embedded, while cells
        that already have Asset identity remain independent.
        Use only when images were generated by varying two or more parameter
        axes (e.g. LoRA strength × prompt).

        A header is text, or a dict of named values when one side of the grid
        covers several parameters: {"Steps": 500, "LoRA": "Chard"}. Each name
        with more than one value becomes toggles above the grid. The first name
        is the outer heading, the last one changes from line to line.

        Args:
            media_ids: Media IDs or ToolResults in row-major order. Length must == rows * cols.
            rows: Number of rows.
            cols: Number of columns.
            row_headers: Text or named values for each row. Length must == rows.
            col_headers: Text or named values for each column. Length must == cols.
            title: Grid title.
            description: Optional description.

        Returns:
            Dict with keys: "media_id" (int), "title" (str), "rows", "cols", etc.
        """
        return await self._build_sweep(
            media_ids=media_ids,
            rows=rows,
            cols=cols,
            row_headers=row_headers,
            col_headers=col_headers,
            title=title,
            description=description,
        )

    async def _build_sweep(
        self,
        *,
        media_ids: Sequence[ToolResult | int],
        rows: int,
        cols: int,
        row_headers: Sequence[str | dict[str, Any]],
        col_headers: Sequence[str | dict[str, Any]],
        title: str,
        description: str = "",
        view_id: str | None = None,
    ) -> dict[str, Any]:
        from .tools.assemble_grid import create_parameter_sweep as _create_parameter_sweep

        # Normalize ToolResults to ints
        normalized: list[int] = []
        for item in media_ids:
            if isinstance(item, ToolResult):
                if item.media_id is None:
                    raise ValueError("ToolResult has no media_id — was it saved to library?")
                normalized.append(item.media_id)
            elif isinstance(item, int):
                normalized.append(item)
            else:
                raise TypeError(f"Expected ToolResult or int, got {type(item)}")

        raw = await _create_parameter_sweep(
            media_ids=normalized,
            rows=rows,
            cols=cols,
            row_headers=list(row_headers),
            col_headers=list(col_headers),
            title=title,
            description=description,
            session=self.session,
            chat_id=self.chat_id,
            workspace_dir=self.workspace_dir,
            project_id=self.project_id,
            view_id=view_id,
        )
        if isinstance(raw, str) and raw.startswith("Error:"):
            raise RuntimeError(raw[6:].strip())

        # Parse out the media_id from the result string
        import re
        match = re.search(r'media_id=(\d+)', raw)
        grid_media_id = int(match.group(1)) if match else None
        return {
            "media_id": grid_media_id,
            "title": title,
            "description": description,
            "rows": rows,
            "cols": cols,
            "row_headers": list(row_headers),
            "col_headers": list(col_headers),
            "cell_count": len(normalized),
        }

    async def _load_sweep(self, grid: dict[str, Any] | int) -> dict[str, Any]:
        """Read an existing sweep back into headers + a row-major id matrix."""
        from database import MediaItem
        from grid_labels import join_headers
        from sqlalchemy import select as _select

        grid_id = grid.get("media_id") if isinstance(grid, dict) else int(grid)
        if grid_id is None:
            raise ValueError("grid dict has no media_id")

        row = await self.session.execute(
            _select(MediaItem).where(MediaItem.id == grid_id)
        )
        item = row.scalar_one_or_none()
        if item is None:
            raise ValueError(f"No media item {grid_id}")
        if item.file_format != "stimmagrid.json":
            raise ValueError(
                f"Media {grid_id} is a {item.file_format}, not a parameter sweep"
            )

        content = json.loads(item.raw_metadata or "{}")
        rows = int(content.get("rows") or 0)
        cols = int(content.get("cols") or 0)
        if not rows or not cols:
            raise ValueError(f"Grid {grid_id} has no usable rows/cols")

        # Cells store paths, not ids. The generation record keeps the ids in
        # row-major order, so prefer it and fall back to a path lookup.
        ids: list[int] = []
        try:
            gen = json.loads(item.generation_metadata or "{}")
            ids = [
                s["media_id"]
                for s in (gen.get("source_inputs") or [])
                if s.get("role") == "cell" and s.get("media_id") is not None
            ]
        except (ValueError, TypeError, KeyError):
            ids = []

        if len(ids) != rows * cols:
            paths = [c.get("path") for c in content.get("cells") or []]
            found = await self.session.execute(
                _select(MediaItem.id, MediaItem.file_path).where(
                    MediaItem.file_path.in_([p for p in paths if p])
                )
            )
            by_path = {fp: mid for mid, fp in found.all()}
            ids = [by_path.get(p) for p in paths]
            if len(ids) != rows * cols or any(i is None for i in ids):
                raise ValueError(
                    f"Could not recover all {rows * cols} cells of grid {grid_id} — "
                    "rebuild it with create_parameter_sweep instead."
                )

        from container_service import container_title_for_media

        title = await container_title_for_media(self.session, media_id=grid_id)

        return {
            "media_id": grid_id,
            "title": title or "",
            "description": content.get("description") or "",
            "rows": rows,
            "cols": cols,
            "row_headers": join_headers(content.get("row_headers"), content.get("row_labels")),
            "col_headers": join_headers(content.get("col_headers"), content.get("col_labels")),
            "view_id": content.get("view_id"),
            "matrix": [ids[r * cols:(r + 1) * cols] for r in range(rows)],
        }

    async def extend_parameter_sweep(
        self,
        grid: dict[str, Any] | int,
        *,
        add_cols: SweepLines | None = None,
        add_rows: SweepLines | None = None,
        replace_cols: SweepLines | None = None,
        replace_rows: SweepLines | None = None,
        title: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Add or replace whole rows/columns of an existing parameter sweep.

        Use this instead of re-listing every cell by hand when a sweep grows a
        new axis value or one row needs regenerating. Existing cells are carried
        over by reading them back off the grid, so a 56-cell sweep gaining seven
        columns only requires the 56 new cells — never a hand-transcribed list of
        the old ones, where a single transposed id silently mislabels the result.

        Each argument maps a header to that row's/column's cells, in the order
        the opposite axis already has. Column entries must be one per existing
        row; row entries one per existing column. Replacements are matched on
        header and must already exist; additions must not.

            grid = await stimma.create_parameter_sweep(...)      # 8x7
            grid = await stimma.extend_parameter_sweep(
                grid,
                add_cols={"Dropstock 1400": cells_1400},         # 8 cells
                replace_rows={"Skatepark ledge": skatepark_row}, # 7 cells (now 8)
            )

        When headers name their values, pass (header, cells) pairs instead:

            add_cols=[({"Steps": 3500, "LoRA": "Chard"}, cells_a),
                      ({"Steps": 3500, "LoRA": "Dropstock"}, cells_b)]

        New lines then join the group they belong to, rather than going last.

        Returns the same dict shape as create_parameter_sweep, for the NEW grid;
        the original is left untouched.
        """
        from grid_labels import header_text, nested_order, same_header

        base = await self._load_sweep(grid)
        row_headers = list(base["row_headers"])
        col_headers = list(base["col_headers"])
        matrix = [list(r) for r in base["matrix"]]
        rows_nested = nested_order(row_headers) == list(range(len(row_headers)))
        cols_nested = nested_order(col_headers) == list(range(len(col_headers)))

        def lines(given: SweepLines | None) -> list[tuple[Any, Any]]:
            return list(given.items()) if isinstance(given, dict) else list(given or [])

        def find(headers: list, header: Any) -> int | None:
            return next((i for i, h in enumerate(headers) if same_header(h, header)), None)

        def texts(headers: list) -> list[str]:
            return [header_text(h) for h in headers]

        def ids_of(cells: Sequence[ToolResult | int], expected: int, label: str) -> list[int]:
            out: list[int] = []
            for c in cells:
                if isinstance(c, ToolResult):
                    if c.media_id is None:
                        raise ValueError(
                            f"{label}: a ToolResult has no media_id — was it saved?"
                        )
                    out.append(c.media_id)
                elif isinstance(c, int):
                    out.append(c)
                else:
                    raise TypeError(f"{label}: expected ToolResult or int, got {type(c)}")
            if len(out) != expected:
                raise ValueError(f"{label}: expected {expected} cells, got {len(out)}")
            return out

        # Replacements first, against the original geometry.
        for header, cells in lines(replace_rows):
            ri = find(row_headers, header)
            if ri is None:
                raise ValueError(
                    f"replace_rows: no row {header_text(header)!r}. Rows are: {texts(row_headers)}"
                )
            got = ids_of(cells, len(col_headers), f"replace_rows[{header_text(header)!r}]")
            matrix[ri] = got

        for header, cells in lines(replace_cols):
            ci = find(col_headers, header)
            if ci is None:
                raise ValueError(
                    f"replace_cols: no column {header_text(header)!r}. Columns are: {texts(col_headers)}"
                )
            got = ids_of(cells, len(row_headers), f"replace_cols[{header_text(header)!r}]")
            for ri, mid in enumerate(got):
                matrix[ri][ci] = mid

        for header, cells in lines(add_cols):
            if find(col_headers, header) is not None:
                raise ValueError(
                    f"add_cols: column {header_text(header)!r} already exists — use replace_cols."
                )
            got = ids_of(cells, len(row_headers), f"add_cols[{header_text(header)!r}]")
            col_headers.append(header)
            for ri, mid in enumerate(got):
                matrix[ri].append(mid)

        for header, cells in lines(add_rows):
            if find(row_headers, header) is not None:
                raise ValueError(
                    f"add_rows: row {header_text(header)!r} already exists — use replace_rows."
                )
            got = ids_of(cells, len(col_headers), f"add_rows[{header_text(header)!r}]")
            row_headers.append(header)
            matrix.append(got)

        # A grid that was grouped stays grouped; one in its own order keeps it.
        if cols_nested:
            order = nested_order(col_headers)
            col_headers = [col_headers[i] for i in order]
            matrix = [[row[i] for i in order] for row in matrix]
        if rows_nested:
            order = nested_order(row_headers)
            row_headers = [row_headers[i] for i in order]
            matrix = [matrix[i] for i in order]

        return await self._build_sweep(
            media_ids=[mid for row in matrix for mid in row],
            rows=len(row_headers),
            cols=len(col_headers),
            row_headers=row_headers,
            col_headers=col_headers,
            title=title if title is not None else base["title"],
            description=description if description is not None else base["description"],
            view_id=base["view_id"],
        )

    async def search_options(
        self, tool, parameter: str, query: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Look up the values a searchable tool parameter accepts, such as a voice.

        ``tool`` is a tool function from stimma.tools, or a tool id. Each result
        has ``value`` (what to pass to the tool) and ``label``, usually with a
        ``description``. An empty query lists the first options.
        """
        from providers.registry import ProviderRegistry

        tool_id = tool if isinstance(tool, str) else getattr(tool, "tool_id", None)
        if not tool_id:
            raise ValueError("Pass a tool function from stimma.tools, or a tool id.")
        entry = ProviderRegistry.get_instance().get_tool(tool_id)
        if not entry:
            raise ValueError(f"Tool '{tool_id}' not found.")
        provider, descriptor = entry
        props = (descriptor.parameter_schema or {}).get("properties") or {}
        if (props.get(parameter) or {}).get("x-search-options") is not True:
            searchable = [k for k, v in props.items() if (v or {}).get("x-search-options") is True]
            raise ValueError(
                f"'{parameter}' has no searchable options on '{tool_id}'. "
                + (f"Searchable: {', '.join(searchable)}." if searchable
                   else "Its accepted values are in the tool's .stimma/tools file.")
            )
        return await provider.search_options(
            descriptor.id, parameter, str(query or "")[:100], max(1, min(int(limit), 100)),
        )

    async def refresh_catalog(self) -> dict[str, Any]:
        """Re-read the tool catalog from every provider and rewrite `.stimma/`.

        The `.stimma/` tree is a snapshot taken when the turn started — reading
        an enum file does not refresh it. If a model, LoRA, or checkpoint was
        added since (a training run writing new checkpoints, say), call this and
        then re-read the file. It forces providers to re-enumerate rather than
        trusting their own change detection, so it also covers a provider whose
        cache went stale on its side.

        Returns {"tools": int, "changed": [str], "enums": [str]} — `changed`
        lists enum files whose contents differ from before the refresh.
        """
        from providers.registry import ProviderRegistry
        from .tool_fs import materialize_tool_fs_with_lora_notes

        root = Path(self.workspace_dir) / ".stimma"
        before = {
            p.name: p.read_text(encoding="utf-8")
            for p in sorted((root / "enums").glob("*.txt"))
        } if (root / "enums").is_dir() else {}

        registry = ProviderRegistry.get_instance()
        await registry.refresh_tools(force_refresh=True)
        await materialize_tool_fs_with_lora_notes(registry, self.workspace_dir)

        after = {
            p.name: p.read_text(encoding="utf-8")
            for p in sorted((root / "enums").glob("*.txt"))
        } if (root / "enums").is_dir() else {}

        changed = sorted(
            name for name in set(before) | set(after)
            if before.get(name) != after.get(name)
        )
        return {
            "tools": len(registry.list_all_tools()),
            "changed": changed,
            "enums": sorted(after),
        }

    # Backward compat aliases
    async def assemble_parameter_grid(self, *args, **kwargs):
        return await self.create_parameter_sweep(*args, **kwargs)

    async def assemble_grid(self, *args, **kwargs):
        return await self.create_parameter_sweep(*args, **kwargs)

    async def create_set(
        self,
        items: Iterable[ToolResult | int] | None = None,
        title: str | None = None,
        media_ids: Iterable[ToolResult | int] | None = None,
        description: str | None = None,
    ) -> int:
        """Group media items into a set. Returns the set's media_id.

        Items can be ToolResult objects (from call_tool) or media_id ints.
        The set appears as a single item in the library browse view.
        Members are hidden from browse individually.
        """
        if items is None:
            items = media_ids
        if items is None:
            raise ValueError("No items to group into a set")
        # Accepted for compatibility with older stimpacks/examples. Sets currently
        # store only media IDs and a title.
        _ = description

        media_ids: list[int] = []
        for item in items:
            if isinstance(item, ToolResult):
                if item.media_id is None:
                    raise ValueError("ToolResult has no media_id — was it saved to library?")
                media_ids.append(item.media_id)
            elif isinstance(item, int):
                media_ids.append(item)
            else:
                raise TypeError(f"Expected ToolResult or int, got {type(item)}")

        if not media_ids:
            raise ValueError("No items to group into a set")

        from routes.media import create_set_from_media, CreateSetRequest
        request = CreateSetRequest(media_ids=media_ids, title=title)
        response = await create_set_from_media(request, session=self.session)
        if self.project_id is not None:
            from project_service import attach_media_to_project
            await attach_media_to_project(self.session, self.project_id, response.media_id)
            await self.session.commit()
        return response.media_id

    async def flush(self) -> None:
        # show() appends in the worker while this drain runs on the owner loop.
        with self._display_lock:
            pending = list(self._pending_display_calls)
            self._pending_display_calls.clear()
        for payload in pending:
            # Auto-save workspace paths to library before displaying
            saved_media_ids = await self._auto_save_paths(payload.get("paths") or [])
            # Merge saved media_ids with any existing ones, drop the paths
            all_media_ids = list(payload.get("media_ids") or []) + saved_media_ids
            created: dict[str, int] = {}
            card = self._card_for_show(payload, all_media_ids)
            if card is not None:
                receipt = await self._show_into_card(card, payload, all_media_ids)
            else:
                receipt = await show_tool(
                    role=payload["role"],
                    media_ids=all_media_ids or None,
                    paths=None,
                    title=payload["title"],
                    session=self.session,
                    chat_id=self.chat_id,
                    workspace_dir=self.workspace_dir,
                    **self._card_kwargs(payload, created),
                    **payload.get("revision", {}),
                )
                self._remember_card(payload, created)
            if isinstance(receipt, str) and receipt.startswith("Error:"):
                raise ValueError(receipt)
            self._shown_media_ids.extend(all_media_ids)
            self._shown_labels.extend(str(mid) for mid in (payload.get("media_ids") or []))
            shown_paths = payload.get("paths") or []
            if len(shown_paths) == len(saved_media_ids):
                self._shown_labels.extend(f"{p}→{mid}" for p, mid in zip(shown_paths, saved_media_ids))
            else:
                self._shown_labels.extend(str(mid) for mid in saved_media_ids)
            if payload["role"] == "final" and receipt:
                self._display_receipts.append(str(receipt))

    def _card_key(self, payload: dict) -> tuple[str, str] | None:
        # Only titled, plain shows collect: revisions and artifacts are their own.
        if not payload.get("title") or payload.get("revision"):
            return None
        return (payload["title"], payload["role"])

    def _card_kwargs(self, payload: dict, created: dict) -> dict:
        key = self._card_key(payload)
        if key is None:
            return {}
        return {"_append_to_item": self._show_cards.get(key), "_created_item": created}

    def _remember_card(self, payload: dict, created: dict) -> None:
        key = self._card_key(payload)
        if key is not None and created.get("id") is not None:
            self._show_cards[key] = created["id"]

    def _card_for_show(self, payload: dict, media_ids: list[int]):
        """The result card a show belongs in, if any.

        Results a run made are already in its card, so showing them claims the
        card (commits them, takes the title) rather than making a second card.
        Later shows under that title add to it.
        """
        if payload.get("revision") or not media_ids:
            return None
        for card in reversed(self._cards):
            if card.live and all(card.holds(mid) for mid in media_ids):
                return card
        title = payload.get("title")
        if title:
            for card in reversed(self._cards):
                if card.claimed and card.title == title:
                    return card
        return None

    async def _show_into_card(self, card, payload: dict, media_ids: list[int]) -> str:
        from database import MediaItem
        from utils.websocket import ws_manager
        from .result_cards import shown_receipt
        from .tools.show import _apply_show_disposition

        role = payload["role"]
        async with self._fresh_session_maker()() as session:
            asset_ids = await _apply_show_disposition(
                session=session, chat_id=self.chat_id, media_ids=media_ids, role=role)
            formats = dict((await session.execute(
                select(MediaItem.id, MediaItem.file_format).where(MediaItem.id.in_(media_ids))
            )).all())
            await session.commit()
        for mid, asset_id in zip(media_ids, asset_ids):
            card.attach(mid, asset_id, formats.get(mid))
        if role == "final":
            card.role = "final"
        if payload.get("title"):
            card.title = payload["title"]
        card.claimed = True
        await self._write_card(card)
        if role == "final":
            for mid, asset_id in zip(media_ids, asset_ids):
                if asset_id is not None:
                    await ws_manager.broadcast("asset_created", {"asset_id": asset_id, "media_id": mid})
        return shown_receipt(media_ids, dict(zip(media_ids, asset_ids)))

    async def _write_card(self, card) -> None:
        """Put a result card's state in its chat item, creating it the first time."""
        async with card.write_lock:
            await self._write_card_locked(card)

    async def _write_card_locked(self, card) -> None:
        from database import ChatItem
        from utils.websocket import ws_manager
        from .result_cards import card_item_fields

        card.dirty = False
        fields = card_item_fields(card)
        async with self._fresh_session_maker()() as session:
            if card.item_id is None:
                item = ChatItem(chat_id=self.chat_id, item_type="media_display", **fields)
                session.add(item)
                await session.commit()
                card.item_id = item.id
                event = "chat_item_created"
            else:
                item = await session.get(ChatItem, card.item_id)
                if item is None:
                    return
                for key, value in fields.items():
                    setattr(item, key, value)
                await session.commit()
                event = "chat_item_updated"
            data = item.to_dict()
        # Live while it runs (a reopened card too), so stale cleanup leaves it be.
        live_key = (get_current_profile(), card.item_id)
        if card.status == "in_progress":
            _live_progress_items.add(live_key)
        else:
            _live_progress_items.discard(live_key)
        await ws_manager.broadcast(event, {"chat_id": self.chat_id, "item": data})

    async def _flush_cards(self, finish: str | None = None) -> None:
        """Bring every live result card up to date; ``finish`` ends them."""
        from .result_cards import run_progress

        if not self._cards:
            return
        session_maker = self._fresh_session_maker()
        for card in self._cards:
            if finish is not None and (card.status == "in_progress" or any(
                    slot.status in ("pending", "generating") for slot in card.slots)):
                card.finish(finish)
            if finish is not None:
                card.ended = True
                card.dirty = True
            if not card.live:
                continue
            if finish is None:
                await card.refresh_job_states(session_maker)
            if card.dirty or card.item_id is None:
                try:
                    await self._write_card(card)
                except Exception as e:
                    log.warning(f"result card: update failed: {e}")
            if finish is not None and card.item_id is not None:
                _live_progress_items.discard((get_current_profile(), card.item_id))
        self._control.progress = run_progress(self._cards)

    def batch(self, title: str | None = None, *, total: int):
        """Group calls into one result card with ``total`` slots: ``with stimma.batch("Dance videos", total=10):``.

        For a fixed list worked through by a loop or workers. A gather over the
        list does this by itself.
        """
        from .result_cards import ResultCard
        return _CardScope(self, ResultCard(title=title, total=int(total), declared=True))

    def stream(self, title: str | None = None):
        """Group open-ended calls ("until I say stop") into one result card with no count:
        ``with stimma.stream("Market vendors"):``."""
        from .result_cards import ResultCard
        return _CardScope(self, ResultCard(title=title, stream=True))

    async def _flush_display_live(self, *, all_pending: bool = False) -> None:
        """Put what the code has shown so far into the chat while it runs.

        A run that loops (generate until told to stop) never reaches its final
        flush, so without this nothing it shows would ever appear. Uses a fresh
        session: the script uses self.session concurrently. ``all_pending``
        (the run has stopped) uses the final flush.
        """
        if all_pending:
            await self.flush()
            return
        with self._display_lock:
            ready = list(self._pending_display_calls)
            self._pending_display_calls.clear()
        if not ready:
            return
        async with self._fresh_session_maker()() as session:
            for payload in ready:
                paths = payload.get("paths") or []
                created: dict[str, int] = {}
                try:
                    saved = await self._auto_save_paths(paths, session=session)
                    media_ids = list(payload.get("media_ids") or []) + saved
                    card = self._card_for_show(payload, media_ids)
                    if card is not None:
                        receipt = await self._show_into_card(card, payload, media_ids)
                    else:
                        receipt = await show_tool(
                            role=payload["role"],
                            media_ids=media_ids or None,
                            paths=None,
                            title=payload["title"],
                            session=session,
                            chat_id=self.chat_id,
                            workspace_dir=self.workspace_dir,
                            **self._card_kwargs(payload, created),
                            **payload.get("revision", {}),
                        )
                except Exception as e:
                    # One show that fails (a file that can't be saved) mustn't
                    # stop the code or the shows after it.
                    await session.rollback()
                    receipt = f"Error: {type(e).__name__}: {e}"
                if isinstance(receipt, str) and receipt.startswith("Error:"):
                    # The code goes on; tell it on its own output, not by raising.
                    (self._stdout_print or print)(f"[show] {receipt}")
                    continue
                self._remember_card(payload, created)
                self._shown_media_ids.extend(media_ids)
                self._shown_labels.extend(str(mid) for mid in payload.get("media_ids") or [])
                if len(paths) == len(saved):
                    self._shown_labels.extend(f"{p}→{mid}" for p, mid in zip(paths, saved))
                else:
                    self._shown_labels.extend(str(mid) for mid in saved)
                if payload["role"] == "final" and receipt:
                    self._display_receipts.append(str(receipt))

    async def _auto_save_paths(self, paths: list[str], session=None) -> list[int]:
        """Save shown workspace paths to the library, each with the sources
        recorded for that file. A path whose bytes already are a library item
        (an untouched tool result, a copy) is that item, not a new one."""
        if not paths:
            return []
        from .file_sources import library_item_for_file

        session = session or self.session
        saved_ids: list[int] = []
        for path in paths:
            full = Path(path) if Path(path).is_absolute() else Path(self.workspace_dir) / path
            existing = await library_item_for_file(session, full, self.project_id)
            if existing is not None:
                saved_ids.append(existing)
                continue
            await self._note_unsourced(session, full)
            if self.chat_id is None:
                raise ValueError("Agent draft requires a chat")
            raw = await save_workspace_file(
                session=session,
                path=path,
                workspace_dir=self.workspace_dir,
                save_tags=None,
                chat_id=self.chat_id,
                project_id=self.project_id,
            )
            if isinstance(raw, str) and not raw.startswith("Error:"):
                data = json.loads(raw)
                saved_ids.append(data["media_id"])
            else:
                log.warning(f"[flush] Auto-save failed for {path}: {raw}")
        return saved_ids

    async def _note_unsourced(self, session, path: Path) -> None:
        """Tell the code, on its own output, that a media file is being saved
        with no record of what it was made from."""
        from .file_sources import unrecorded_note
        read = self._source_tracking.drawings if self._source_tracking is not None else set()
        note = await unrecorded_note(session, self.workspace_dir, path, drawings=bool(read - {path.resolve()}))
        if note:
            self._print_note(note)

    def _print_note(self, note: str) -> None:
        if note not in self._unsourced_noted:
            self._unsourced_noted.add(note)
            (self._stdout_print or print)(note)

    async def _build_edit_provenance(self, source_media_ids: list[int], session=None, base: int | None = None) -> dict[str, Any]:
        """Build provenance for an agent-edited file with inherited lineage_trace."""
        from .file_sources import build_edit_provenance
        return await build_edit_provenance(session or self.session, source_media_ids, base=base)

    async def _resolve_media_or_path(self, value: str | Path | int) -> Path:
        if isinstance(value, int):
            from sqlalchemy.ext.asyncio import async_sessionmaker

            # Layout exports can run in gather(). Each lookup owns its read
            # transaction so concurrent exports cannot invalidate the chat's
            # session or another export's connection checkout.
            async with async_sessionmaker(self.session.bind, expire_on_commit=False)() as session:
                file_path = await session.scalar(select(MediaItem.file_path).where(MediaItem.id == value))
            if not file_path:
                raise FileNotFoundError(f"Media {value} not found")
            return Path(file_path)
        return self._resolve_path(value)

    def _resolve_path(self, value: str | Path) -> Path:
        path = Path(value)
        if not path.is_absolute():
            path = self.workspace_dir / path
        return path

    def _save_pil_image(self, img: Image.Image) -> str:
        """Save a PIL Image to a temp file in the workspace, return the path."""
        self._pil_save_counter = getattr(self, "_pil_save_counter", 0) + 1
        filename = f"_adjust_{self._pil_save_counter:04d}.png"
        path = self.workspace_dir / filename
        png_compatible(img).save(path)
        return str(path)

    def _normalize_show_inputs(
        self,
        item: ToolResult | str | Path | int | Iterable[ToolResult | str | Path | int],
    ) -> tuple[list[str], list[int]]:
        # Unwrap dicts with media_id (e.g. create_parameter_sweep results)
        if isinstance(item, dict) and "media_id" in item:
            item = item["media_id"]
        values = list(item) if isinstance(item, Iterable) and not isinstance(item, (str, Path, ToolResult, Image.Image)) else [item]
        paths: list[str] = []
        media_ids: list[int] = []
        for value in values:
            if isinstance(value, dict) and "media_id" in value:
                media_ids.append(value["media_id"])
            elif isinstance(value, ToolResult):
                if value.media_id is not None:
                    media_ids.append(value.media_id)
                else:
                    paths.append(str(value.path))
            elif isinstance(value, Image.Image):
                paths.append(self._save_pil_image(value))
            elif isinstance(value, int):
                media_ids.append(value)
            else:
                paths.append(str(value))
        return paths, media_ids


def _format_run_code_receipt(
    successes: list[ToolResult],
    failures: list[dict[str, Any]],
    *, workspace_dir: Path | None = None,
    cancelled: list[dict[str, Any]] | None = None,
) -> str | None:
    if not successes and not failures and not cancelled:
        return None

    def _short_prompt(p: str | None) -> str:
        if not p:
            return ""
        s = p.strip().replace("\n", " ")
        return s if len(s) <= 80 else s[:77] + "..."

    def _fmt_success(r: ToolResult) -> str:
        mid = f"media_id={r.media_id}" if r.media_id is not None else "media_id=?"
        tool = r.tool_name or "tool"
        sp = _short_prompt(r.prompt)
        line = f"  - {mid} — {tool}" + (f', prompt="{sp}"' if sp else "")
        if workspace_dir is not None:
            path = r.path if r.path.is_absolute() else workspace_dir / r.path
            if path.is_relative_to(workspace_dir):
                line += f"; workspace_file={path.relative_to(workspace_dir).as_posix()!r}"
        if r.media_id is not None and r.seed is not None:
            # The anchoring handle for follow-ups ("more like this one", "same
            # but ..."): reuse this result's recorded settings rather than
            # re-describing from scratch.
            line += f"  [iterate: params_from={r.media_id}; keep seed={r.seed} for a near-miss]"
        from .prompt_handling import choices_line
        drawn = choices_line(r.choices, r.draw_seed)
        if drawn:
            line += f"\n      {drawn}"
        return line

    lines: list[str] = []
    if successes:
        s_word = "generation" if len(successes) == 1 else "generations"
        lines.append(f"This run produced {len(successes)} {s_word}:")
        if len(successes) <= 20:
            lines.extend(_fmt_success(r) for r in successes)
        else:
            lines.extend(_fmt_success(r) for r in successes[:3])
            middle = successes[3:-3]
            middle_ids = [str(r.media_id) for r in middle if r.media_id is not None]
            if len(middle_ids) <= 200:
                lines.append(f"  ... {len(middle)} more: media_id " + ", ".join(middle_ids))
            else:
                lines.append(f"  ... {len(middle)} more — library(action='browse', scope='chat') pages through them")
            lines.extend(_fmt_success(r) for r in successes[-3:])

    if successes and workspace_dir is not None:
        lines.append("The workspace files already exist in this chat. Use those relative paths directly "
                     "with view_image, Python, or package members; no copy or shell lookup is needed.")

    if failures:
        if successes:
            lines.append("")
        f_word = "call" if len(failures) == 1 else "calls"
        lines.append(f"{len(failures)} {f_word} failed:")
        for f in failures:
            tool = f.get("tool_id") or "tool"
            sp = _short_prompt(f.get("prompt"))
            err = f.get("error") or "unknown error"
            prompt_part = f' prompt="{sp}" — ' if sp else " — "
            lines.append(f"  - {tool}:{prompt_part}{err}")

    if cancelled:
        if successes or failures:
            lines.append("")
        c_word = "call was" if len(cancelled) == 1 else "calls were"
        lines.append(f"{len(cancelled)} {c_word} cancelled on purpose:")
        for c in cancelled[:20]:
            sp = _short_prompt(c.get("prompt"))
            lines.append(f"  - {c.get('tool_id') or 'tool'}" + (f': prompt="{sp}"' if sp else ""))
        if len(cancelled) > 20:
            lines.append(f"  ... {len(cancelled) - 20} more")

    lines.append("")
    if successes and failures:
        lines.append(
            "These media IDs are still valid — if they're useful, reuse them. "
            "Only retry the failed calls; don't regenerate work that already succeeded."
        )
    elif successes:
        lines.append(
            "These media IDs are still valid — if they're useful, reuse them rather than regenerating."
        )
    elif failures:
        lines.append("Retry only the failed calls.")

    body = "\n".join(lines)
    return f"<system-reminder>\n{body}\n</system-reminder>"


# Smart/Unicode punctuation that LLMs habitually emit but CPython rejects as an
# "invalid character" when it lands in a token position (operators, separators).
# The same characters inside string literals and comments parse fine, so we only
# ever touch the ones that actually trigger a SyntaxError — never string content.
#
# Scoped deliberately to the dash + space family, which are unambiguous: they can
# only ever be operators/separators, never string delimiters. Curly QUOTES are
# excluded on purpose — used as delimiters they're paired, and repairing one side
# leaves the other orphaned (a worse error); used as legitimate string content
# they never raise and must be preserved verbatim.
_LLM_PUNCT_FIXUPS = {
    "—": "-",   # — em dash
    "–": "-",   # – en dash
    "‒": "-",   # ‒ figure dash
    "―": "-",   # ― horizontal bar
    "−": "-",   # − minus sign
    " ": " ",   #   non-breaking space
}


def _globals_to_nonlocals(run_fn) -> None:
    """Make ``global x`` in the agent's functions mean its top-level ``x``.

    The agent writes code as a module, but it runs inside ``__stimma_run__``,
    so its top-level names are that function's locals and ``global x`` in a
    worker function finds nothing (NameError). ``nonlocal`` is what it means.
    """
    import ast

    def bound_here(stmts) -> set[str]:
        names: set[str] = set()
        todo = list(stmts)
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
                continue  # its body is its own scope
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                # Its loop targets are its own; `:=` inside it binds out here.
                inner = list(ast.iter_child_nodes(node))
                while inner:
                    child = inner.pop()
                    if isinstance(child, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        continue  # a scope of its own: its := binds there
                    if isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
                        names.add(child.target.id)
                    inner.extend(ast.iter_child_nodes(child))
                continue
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
            elif isinstance(node, ast.alias):
                names.add((node.asname or node.name).split(".")[0])
            todo.extend(ast.iter_child_nodes(node))
        return names

    top = bound_here(run_fn.body) - {"stimma"}
    if not top:
        return
    for node in ast.walk(run_fn):
        if node is run_fn or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for i, stmt in enumerate(node.body):
            if isinstance(stmt, ast.Global):
                outer = [n for n in stmt.names if n in top]
                if not outer:
                    continue
                rest = [n for n in stmt.names if n not in top]
                replacement = [ast.copy_location(ast.Nonlocal(names=outer), stmt)]
                if rest:
                    replacement.append(ast.copy_location(ast.Global(names=rest), stmt))
                node.body[i:i + 1] = replacement


def _wrap_run_code(code: str) -> str:
    """Indent agent code into the `async def __stimma_run__()` wrapper."""
    wrapper = "async def __stimma_run__():\n"
    if code.strip():
        for line in code.splitlines():
            wrapper += f"    {line}\n"
    else:
        wrapper += "    return None\n"
    return wrapper


def _repair_llm_punct(code: str) -> str:
    """Surgically replace smart punctuation that breaks Python parsing.

    Compiles the wrapped code; on a SyntaxError whose offending character is a
    known smart-punctuation lookalike, replaces just that one character and
    retries. Characters inside string literals/comments never raise, so they are
    never touched. If the failing character isn't a known fixup, we return the
    code unchanged and let the normal compile() surface the real error.
    """
    if not any(ch in code for ch in _LLM_PUNCT_FIXUPS):
        return code
    import ast

    for _ in range(200):  # bounded: each pass repairs at most one character
        try:
            compile(_wrap_run_code(code), "<stimma_run_code>", "exec",
                    flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
            return code
        except SyntaxError as e:
            if e.lineno is None or e.offset is None:
                return code
            lines = code.splitlines(keepends=True)
            idx = e.lineno - 2          # wrapper header occupies line 1
            col = e.offset - 1 - 4      # 4-space indent inside the wrapper
            if not (0 <= idx < len(lines)) or col < 0 or col >= len(lines[idx]):
                return code
            repl = _LLM_PUNCT_FIXUPS.get(lines[idx][col])
            if repl is None:
                return code             # a genuine syntax error — leave it alone
            lines[idx] = lines[idx][:col] + repl + lines[idx][col + 1:]
            code = "".join(lines)
    return code


async def run_code_in_sandbox(
    *,
    code: str,
    session: AsyncSession,
    chat_id: int,
    workspace_dir: Path,
    project_workspace_dir: Path | None,
    interrupt_checker,
    shown_media_ids: set[int] | None = None,
    enabled_stimpacks: list[str] | None = None,
    project_id: int | None = None,
    effective_model_slug: str | None = None,
    control=None,
) -> str:
    stdout = io.StringIO()
    owner_task = asyncio.current_task()
    initial_cancels = owner_task.cancelling()

    # Both the backend and the worker use these roots, with different cwd.
    workspace_dir = Path(workspace_dir).absolute()
    project_workspace_dir = Path(project_workspace_dir).absolute() if project_workspace_dir else None

    def _printer(*args, **kwargs):
        py_builtins.print(*args, file=stdout, **kwargs)

    sdk_instance = StimmaSDK(
        session=session,
        chat_id=chat_id,
        workspace_dir=workspace_dir,
        project_workspace_dir=project_workspace_dir,
        interrupt_checker=interrupt_checker,
        project_id=project_id,
        effective_model_slug=effective_model_slug,
        control=control,
    )

    from .code_execution import SDKBridge, CodeWorker, add_loop_checkpoints, private_workspaces
    sdk_bridge = SDKBridge(asyncio.get_running_loop(),
                           (StimmaSDK, *StimmaSDK.NAMESPACES.values(), PackageDraft, ContactSheetDraft))
    worker_sdk = sdk_bridge.wrap(sdk_instance)

    # Create a tqdm class bound to this SDK instance so `from tqdm import tqdm` just works
    class _BoundTqdm(ProgressTracker):
        def __init__(self, iterable=None, desc=None, total=None, **kwargs):
            super().__init__(
                iterable=iterable, desc=desc, total=total,
                _chat_id=sdk_instance.chat_id, _sdk=sdk_instance, **kwargs,
            )

    # Module-like object so both `import tqdm` and `from tqdm import tqdm` work
    tqdm_module = SimpleNamespace(tqdm=_BoundTqdm, auto=SimpleNamespace(tqdm=_BoundTqdm))

    # Collect importable modules from enabled stimpacks
    from .stimpacks import get_stimpack_lib_modules
    stimpack_modules = get_stimpack_lib_modules(enabled_stimpacks)
    if stimpack_modules:
        # Warn if any stimpack module collides with built-in allowed modules
        for mod_name in list(stimpack_modules):
            if mod_name in ALLOWED_MODULES:
                log.warning(f"Stimpack module '{mod_name}' shadows built-in module — skipping")
                del stimpack_modules[mod_name]

    sdk_instance._stdout_print = _printer
    builtins = build_safe_builtins(
        workspace_dir,
        _printer,
        stimpack_modules=stimpack_modules or None,
        project_workspace_dir=project_workspace_dir,
    )
    # Patch asyncio.gather so standard Python patterns get stimma's
    # progress tracking and concurrency limits transparently.
    import types as _types
    _patched_asyncio = _types.ModuleType("asyncio")
    _patched_asyncio.__dict__.update(asyncio.__dict__)
    _patched_asyncio.gather = lambda *coros, return_exceptions=False: sdk_instance._gather(
        *coros, return_exceptions=return_exceptions,
    )

    # Build the `stimma.tools.<task>` import namespace, bound to this sdk
    # instance, from the same manifest snapshot as the read-only `.stimma/tools/`
    # stubs the agent browses, so every listed name imports and the signature
    # it `cat`s is the function it `await`s.
    _tools_namespace: dict[str, Any] = {}
    try:
        from providers.registry import ProviderRegistry
        from .tool_fs import build_tools_namespace, listed_manifest
        _tool_manifest = listed_manifest(ProviderRegistry.get_instance(), workspace_dir)
        _tools_namespace = build_tools_namespace(worker_sdk, _tool_manifest)
    except Exception as e:
        log.warning(f"run_code: failed to build stimma.tools namespace: {e}")

    # Wrap __import__ so `import stimma`, `import tqdm`, and
    # `import asyncio` return the sandbox-patched versions.
    _original_import = builtins["__import__"]
    def _import_with_extras(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "stimma":
            return worker_sdk
        if name in ("tqdm", "tqdm.auto"):
            return tqdm_module
        if name == "asyncio":
            return _patched_asyncio
        if name in _tools_namespace:
            return _tools_namespace[name]
        return _original_import(name, globals, locals, fromlist, level)
    builtins["__import__"] = _import_with_extras

    globals_dict: dict[str, Any] = {
        "__builtins__": builtins,
        "__name__": "__stimma_run_code__",
        "__stimma_checkpoint__": None,
        "stimma": worker_sdk,
        "ControlNetInput": ControlNetInput,
        "tqdm": _BoundTqdm,
        "asyncio": _patched_asyncio,
        "json": _SANDBOX_JSON,
        "math": math,
        "random": random,
        "re": re,
        "Path": Path,
        "Image": Image,
        "np": _SANDBOX_NUMPY,
        "numpy": _SANDBOX_NUMPY,
    }

    # Repair smart punctuation (em/en dashes, curly quotes) that LLMs love to
    # emit. Python rejects these outside strings; this fixes only the offending
    # token-position characters, never string/comment contents.
    code = _repair_llm_punct(code)

    # Pre-execution lint — catch SDK misuse before running
    lint_warnings = lint_code(code)
    if lint_warnings:
        from .sdk_help import get_sdk_quick_ref
        return format_lint_errors(lint_warnings) + "\n\n" + get_sdk_quick_ref()

    # Pre-flight validation — check hardcoded tool IDs and media IDs exist
    from .code_lint import validate_hardcoded_refs
    preflight_warnings = await validate_hardcoded_refs(code, session)
    if preflight_warnings:
        from .sdk_help import get_sdk_quick_ref
        return format_lint_errors(preflight_warnings) + "\n\n" + get_sdk_quick_ref()

    wrapper = _wrap_run_code(code)

    def _exec_wrapper():
        import ast
        tree = ast.parse(wrapper, filename="<stimma_run_code>")
        rewritten = ast.parse(wrapper, filename="<stimma_run_code>")
        _globals_to_nonlocals(rewritten.body[0])
        for candidate in (rewritten, tree):
            # The SDK is preloaded. A redundant `import stimma` later in the
            # block must not make earlier SDK calls unbound locals in our wrapper.
            declaration = ast.Global(names=["stimma"])
            ast.copy_location(declaration, candidate.body[0])
            candidate.body[0].body.insert(0, declaration)
            add_loop_checkpoints(candidate)
            ast.fix_missing_locations(candidate)
            try:
                compiled = compile(candidate, "<stimma_run_code>", "exec")
                break
            except SyntaxError:
                # The global->nonlocal rewrite must never break code that
                # compiles as written; the original's error is the real one.
                if candidate is tree:
                    raise
        exec(compiled, globals_dict, globals_dict)
        return globals_dict["__stimma_run__"], private_workspaces()

    sdk = sdk_instance
    try:
        fn, private = await asyncio.to_thread(_exec_wrapper)

        def _stop_while_waiting() -> bool:
            return sdk._control.stop_requested or bool(callable(interrupt_checker) and interrupt_checker())

        # A private worker needs no process-wide lease, even during a long
        # numerical loop, a native call or its cancellation cleanup.
        shared = nullcontext() if private else _code_workspace(
            workspace_dir, should_stop=_stop_while_waiting, on_wait=sdk._control.set_waiting_for_workspace)
        async with shared:
            # The worker copies this context: images its code opens are tagged
            # with their source, and images it saves record theirs.
            from .source_tags import tracking
            with tracking(workspace_dir) as sdk._source_tracking:
                if private:
                    worker = CodeWorker(fn, workspace=workspace_dir)
                else:
                    worker = CodeWorker(fn, lender=_CwdLender(
                        _cwd_state(), _code_cwd_owner.get(), asyncio.get_running_loop()))
                    globals_dict["__stimma_checkpoint__"] = worker.yield_at_checkpoint
            task = worker.start()

            def stop_worker():
                # The same globals are used by nested functions and code
                # running in this worker's executor threads.
                globals_dict["__stimma_checkpoint__"] = worker.cancel_at_checkpoint
                worker.stop()

            interrupted = False
            try:
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=0.5)
                    if done:
                        break
                    await sdk._flush_progress()
                    await sdk._flush_display_live()
                    stop_requested = sdk._control.stop_requested
                    if stop_requested or (callable(interrupt_checker) and interrupt_checker()):
                        interrupted = True
                        stop_worker()
                        break
                if interrupted:
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        if owner_task.cancelling() > initial_cancels or not task.done():
                            raise  # Owner cancellation, not worker completion.
                    await sdk._finalize_progress("cancelled")
                    # What the code had already shown still reaches the chat.
                    try:
                        await sdk._flush_display_live(all_pending=True)
                    except Exception as e:
                        log.warning(f"run_code: showing results after a stop failed: {e}")
                    msg = (
                        "Stopped: the task was canceled, so its code stopped too."
                        if stop_requested else "Error: execution interrupted by user"
                    )
                    receipt = _format_run_code_receipt(sdk._tool_results, sdk._tool_failures, workspace_dir=sdk.workspace_dir, cancelled=sdk._tool_cancellations)
                    if receipt:
                        msg = f"{msg}\n\n{receipt}"
                    return msg
                result = task.result()

            except BaseException:
                stop_worker()
                # Do not restore process cwd or let the caller close its session
                # while worker code / an in-flight SDK call still uses them.
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if task.done() and not task.cancelled():
                    task.exception()
                raise
            finally:
                globals_dict["__stimma_checkpoint__"] = None

        await sdk.flush()
        await sdk._finalize_progress("completed")
    except CodeRunStopped:
        # Stopped before its code started: nothing ran, nothing to show.
        return (
            "Stopped: the task was canceled before its code started."
            if sdk._control.stop_requested else "Error: execution interrupted by user"
        )
    except asyncio.CancelledError:
        # Propagate cancellation — the agent loop handles cleanup
        try:
            sdk_ref = sdk_instance
            if sdk_ref is not None:
                await sdk_ref._finalize_progress("cancelled")
        except Exception:
            pass
        raise
    except Exception as e:
        sdk_ref = sdk_instance
        if sdk_ref is not None and sdk_ref._control.stop_requested:
            # The task was stopped: its in-flight calls ended canceled,
            # which can surface here before the run loop sees the stop.
            try:
                await sdk_ref._finalize_progress("cancelled")
                await sdk_ref._flush_display_live(all_pending=True)
            except Exception as flush_error:
                log.warning(f"run_code: finishing a stopped task: {flush_error}")
            msg = "Stopped: the task was canceled, so its code stopped too."
            receipt = _format_run_code_receipt(sdk_ref._tool_results, sdk_ref._tool_failures, workspace_dir=sdk_ref.workspace_dir, cancelled=sdk_ref._tool_cancellations)
            if receipt:
                msg = f"{msg}\n\n{receipt}"
            return msg
        # Finalize any active progress trackers so they don't stay stuck
        try:
            if sdk_ref is not None:
                await sdk_ref._finalize_progress("error")
        except Exception:
            pass
        tb = traceback.extract_tb(e.__traceback__)
        relevant = [frame for frame in tb if frame.filename == "<stimma_run_code>"]
        location = ""
        if relevant:
            location = f" (line {max(relevant, key=lambda f: f.lineno).lineno - 1})"
        error_msg = f"Error{location}: {type(e).__name__}: {e}"
        if isinstance(e, BaseExceptionGroup):
            # "3 sub-exceptions" says nothing; name what actually failed.
            seen: list[str] = []
            todo = list(e.exceptions)
            while todo:
                sub = todo.pop(0)
                if isinstance(sub, BaseExceptionGroup):
                    todo[:0] = list(sub.exceptions)
                    continue
                line = f"{type(sub).__name__}: {sub}"
                if line not in seen:
                    seen.append(line)
            if seen:
                error_msg += "\nInside it: " + "; ".join(seen[:3])
                if len(seen) > 3:
                    error_msg += f" (and {len(seen) - 3} more)"
        has_specific_hint = False
        if "coroutine" in str(e).lower():
            error_msg += (
                "\n\nHint: You forgot `await`. Async methods must be awaited: "
                "`info = await stimma.library.get(...)`, not `info = stimma.library.get(...)`."
                " Code already runs inside async def — use await directly at the top level."
            )
            has_specific_hint = True
        if "can't be used in 'await'" in str(e).lower():
            error_msg += (
                "\n\nHint: The expression after `await` returned a synchronous value. "
                "Check the called method’s signature and remove `await` for a synchronous method. "
                "For a list of coroutines, await asyncio.gather(*coroutines)."
            )
            has_specific_hint = True
        # Hint for agent-only tool NameErrors (e.g. create_layout, bash)
        if isinstance(e, NameError):
            from .code_lint import AGENT_ONLY_TOOLS
            missing_name = getattr(e, "name", None)
            if missing_name and missing_name in AGENT_ONLY_TOOLS:
                error_msg += (
                    f"\n\nHint: '{missing_name}' is an agent-level tool — it cannot be called "
                    f"inside run_code. Return from run_code and use the {missing_name} tool directly."
                )
                has_specific_hint = True
        # Only append generic SDK quick reference when no specific hint was given
        if not has_specific_hint:
            from .sdk_help import get_sdk_quick_ref
            error_msg += "\n\n" + get_sdk_quick_ref()
        try:
            sdk_ref2 = sdk_instance
            if sdk_ref2 is not None:
                receipt = _format_run_code_receipt(sdk_ref2._tool_results, sdk_ref2._tool_failures, workspace_dir=sdk_ref2.workspace_dir, cancelled=sdk_ref2._tool_cancellations)
                if receipt:
                    error_msg = f"{error_msg}\n\n{receipt}"
        except Exception:
            pass
        return error_msg

    output = stdout.getvalue().strip()
    if result is not None:
        result_text = str(result).strip()
        if result_text:
            output = f"{output}\n{result_text}".strip()
    if not output:
        output = "Code executed successfully."
    if sdk._shown_media_ids:
        output += f" Already displayed {len(sdk._shown_media_ids)} items to user via stimma.show()"
        if sdk._shown_labels:
            output += " (media_id: " + ", ".join(sdk._shown_labels) + ")"
        output += "."
        if shown_media_ids is not None:
            shown_media_ids.update(sdk._shown_media_ids)
    if sdk._display_receipts:
        output += "\n" + "\n".join(sdk._display_receipts)
    receipt = _format_run_code_receipt(sdk._tool_results, sdk._tool_failures, workspace_dir=sdk.workspace_dir, cancelled=sdk._tool_cancellations)
    if receipt:
        output = f"{output}\n\n{receipt}"
    return output


def compute_file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


from .contact_sheet_sdk import ContactSheetDraft, StimmaContactSheetsAPI  # noqa: E402
from .draw_sdk import StimmaDrawAPI  # noqa: E402

StimmaSDK.NAMESPACES = {"library": StimmaLibraryAPI, "packages": StimmaPackagesAPI,
                        "contact_sheets": StimmaContactSheetsAPI, "draw": StimmaDrawAPI,
                        "tasks": StimmaTasksAPI, "timers": StimmaTimersAPI}
import productions.sdk  # noqa: E402,F401  registers stimma.video (experimental: productions/SEAMS.md)
