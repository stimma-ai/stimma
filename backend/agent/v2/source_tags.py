"""Which library media a piece of image data came from, carried on the data itself.

Agent code makes files in ways the platform never sees: open a tool result, crop
it, save it under a new name. To know what such a file was made from, each image
the code opens is tagged with where it came from, the tag travels with the
pixels through Pillow and NumPy, and saving the image records the tag for the
written file (``file_sources``). Order of work does not matter: ten results
loaded up front and saved one by one each keep their own source.

A tag is an ordered tuple of keys: a library media id, or the content hash of a
file (resolved to library media, or to that file's own recorded sources, when
the output is saved). An operation over several images carries all their keys.

Tags follow pixels, not decisions: an image opened only to measure it is not a
source, and neither is one that only steered an ``if``. Bytes carry no tag but
are recognized by content: an image encoded in memory and written later, or
turned into raw bytes and back. Bytes the code changes itself lose their
sources; such code declares them with ``stimma.record_sources`` or ``sources=``
on save.

Tagging is on only while agent code runs (``tracking``). Outside it every patch
here is a pass-through.
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import io
import os
import threading
import types
from pathlib import Path
from typing import Any, Iterable

import numpy
from PIL import Image, ImageChops

from core.logging import get_logger

log = get_logger(__name__)

_ATTR = "_stimma_sources"
Key = int | str

class Tracking:
    """One run of agent code: the chat workspace whose ledger records what its
    saved files were made from, and whether it opened any image file."""

    def __init__(self, workspace_dir: Path | str):
        self.workspace_dir = Path(workspace_dir)
        self.opened = False
        self.drawings: set[Path] = set()  # SVG files read, as text.
        # Raw pixels handed to the code as bytes: hash -> tag.
        self.raw: dict[bytes, tuple[Key, ...]] = {}


_current: contextvars.ContextVar[Tracking | None] = contextvars.ContextVar("stimma_source_tracking", default=None)


@contextlib.contextmanager
def tracking(workspace_dir: Path | str):
    """Tag images opened, and record images saved, by code run inside."""
    state = Tracking(workspace_dir)
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)


@contextlib.contextmanager
def untracked():
    """The platform's own work on behalf of agent code (an SDK call saving a
    file, reading its size) is not the code opening or making an image."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def sources_of(value: Any) -> tuple[Key, ...]:
    """The tag on an image or array; empty for anything else."""
    if isinstance(value, (Image.Image, numpy.ndarray)):
        return getattr(value, _ATTR, None) or ()
    return ()


def _collect(values: Iterable[Any], depth: int = 2) -> tuple[Key, ...]:
    keys: dict[Key, None] = {}
    for value in values:
        if isinstance(value, (list, tuple)) and depth:
            keys.update(dict.fromkeys(_collect(value, depth - 1)))
        else:
            keys.update(dict.fromkeys(sources_of(value)))
    return tuple(keys)


def tag(value: Any, keys: Iterable[Key]) -> Any:
    """Set the tag on an image or array (a no-op for an empty tag)."""
    keys = tuple(dict.fromkeys(keys))
    if keys and isinstance(value, (Image.Image, SourcedArray)):
        setattr(value, _ATTR, keys)
    return value


# --- NumPy --------------------------------------------------------------------

# A blank array shaped like an image holds none of its pixels.
_SHAPE_ONLY = {"zeros_like", "ones_like", "empty_like", "full_like"}


class SourcedArray(numpy.ndarray):
    """An array that remembers the images its values came from."""

    def __array_finalize__(self, obj):
        setattr(self, _ATTR, getattr(obj, _ATTR, None) or ())

    def __array_ufunc__(self, ufunc, method, *inputs, out=None, **kwargs):
        keys = _collect((*inputs, *(out or ()), *kwargs.values()))
        inputs = tuple(_plain(i) for i in inputs)
        kwargs = {name: _plain(value) for name, value in kwargs.items()}  # where=mask
        if out is not None:
            kwargs["out"] = tuple(_plain(o) for o in out)
        result = getattr(ufunc, method)(*inputs, **kwargs)
        if out is not None:
            # In place (a += b): hand back the caller's own arrays, retagged.
            for o in out:
                tag(o, keys)
            return out[0] if len(out) == 1 else out
        return _retag(result, keys)

    def __array_function__(self, func, types, args, kwargs):
        result = super().__array_function__(func, types, args, kwargs)
        if getattr(func, "__name__", "") in _SHAPE_ONLY:
            return result.view(numpy.ndarray) if isinstance(result, numpy.ndarray) else result
        return _retag(result, _collect((*args, *kwargs.values())))

    def tobytes(self, *args, **kwargs):
        return _note_raw(super().tobytes(*args, **kwargs), sources_of(self))

    def __setitem__(self, index, value):
        super().__setitem__(index, value)
        extra = sources_of(value)
        target = self
        while extra and isinstance(target, numpy.ndarray):
            # A view shares its pixels with the array it was cut from.
            if isinstance(target, SourcedArray):
                tag(target, (*sources_of(target), *extra))
            target = target.base

    def __reduce__(self):
        # Pickles and np.save as a plain array.
        return self.view(numpy.ndarray).__reduce__()


# Printed like any other array: repr() names the class.
SourcedArray.__name__ = "array"


def _plain(value: Any) -> Any:
    return value.view(numpy.ndarray) if isinstance(value, SourcedArray) else value


def _retag(result: Any, keys: tuple[Key, ...]) -> Any:
    if not keys:
        return result
    if isinstance(result, numpy.ndarray):
        return tag(result.view(SourcedArray), keys)
    if isinstance(result, tuple):
        return tuple(_retag(r, keys) for r in result)
    if isinstance(result, list):
        return [_retag(r, keys) for r in result]
    return result


def _array_entry(func):
    """np.array / np.asarray: an array made from a tagged image keeps its tag."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _converting():
            result = func(*args, **kwargs)
        return _retag(result, _collect((*args[:1], kwargs.get("object"), kwargs.get("a"))))
    return wrapper


def _frombuffer(buffer, *args, **kwargs):
    return _retag(numpy.frombuffer(buffer, *args, **kwargs), _raw_sources(buffer))


def _save_array(func):
    """np.save / np.savez: the file records what its arrays were made from."""
    @functools.wraps(func)
    def wrapper(file, *args, **kwargs):
        result = func(file, *args, **kwargs)
        if isinstance(file, (str, os.PathLike)):
            path = Path(os.fspath(file))
            suffix = ".npy" if func is numpy.save else ".npz"
            file = path if path.suffix == suffix else Path(f"{path}{suffix}")
        _note_file(file, _collect((*args, *kwargs.values())))
        return result
    return wrapper


def _load(file, *args, **kwargs):
    result = numpy.load(file, *args, **kwargs)
    state, key = _current.get(), _file_key(file)
    if state is None or not key:
        return result
    state.opened = True
    if isinstance(result, numpy.lib.npyio.NpzFile):
        read = type(result).__getitem__
        # Arrays are read from an archive one by one, on access.
        result.__class__ = type("NpzFile", (type(result),), {
            "__getitem__": lambda self, name: _retag(read(self, name), (key,))})
        return result
    return _retag(result, (key,))


def sandbox_numpy() -> types.ModuleType:
    """NumPy as agent code imports it: the real module, except that turning a
    tagged image into an array yields an array carrying that tag."""
    module = types.ModuleType("numpy")
    module.__dict__.update(numpy.__dict__)
    for name in ("array", "asarray", "asanyarray", "ascontiguousarray", "stack", "vstack", "hstack", "dstack",
                 "concatenate"):
        setattr(module, name, _array_entry(getattr(numpy, name)))
    for name in ("save", "savez", "savez_compressed"):
        setattr(module, name, _save_array(getattr(numpy, name)))
    module.frombuffer, module.load = _frombuffer, _load
    return module


# Names skill code may import straight from NumPy (``from numpy import asarray``).
_SWAPPED = {getattr(numpy, name): name for name in (
    "array", "asarray", "asanyarray", "ascontiguousarray", "stack", "vstack", "hstack", "dstack", "concatenate",
    "save", "savez", "savez_compressed", "frombuffer", "load")}

_NUMPY_FUNCTIONS = tuple({type(function) for function in _SWAPPED})


def use_sandbox_numpy(module: types.ModuleType, sandboxed: types.ModuleType) -> None:
    """Skill code imports NumPy itself: hand it the same one agent code gets."""
    for name, value in list(vars(module).items()):
        if value is numpy:
            setattr(module, name, sandboxed)
        elif isinstance(value, _NUMPY_FUNCTIONS) and value in _SWAPPED:
            setattr(module, name, getattr(sandboxed, _SWAPPED[value]))


# --- Pillow -------------------------------------------------------------------

_busy = threading.local()


@contextlib.contextmanager
def _converting():
    """Pillow turns an image into bytes to hand it to NumPy; those bytes are
    never the code's, so they aren't worth hashing."""
    before, _busy.converting = getattr(_busy, "converting", False), True
    try:
        yield
    finally:
        _busy.converting = before


def _note_raw(data: bytes, keys: tuple[Key, ...]) -> bytes:
    state = _current.get()
    if state is not None and keys and not getattr(_busy, "converting", False):
        state.raw[hashlib.sha256(data).digest()] = keys
    return data


def _raw_sources(data: Any) -> tuple[Key, ...]:
    """The tag of the image these raw bytes came from."""
    state = _current.get()
    if state is None:
        return ()
    try:
        keys = state.raw.get(hashlib.sha256(data).digest(), ()) if state.raw else ()
    except (TypeError, ValueError):
        keys = ()
    if not keys:
        state.opened = True  # From somewhere this can't see.
    return keys


def _written_path(fp: Any) -> Path | None:
    """The file behind a path or an open file."""
    name = fp if isinstance(fp, (str, os.PathLike)) else getattr(fp, "name", None)
    return Path(os.fspath(name)) if isinstance(name, (str, os.PathLike)) else None


def _file_key(fp: Any) -> str | None:
    """Content hash of what is being opened: a path, an open file, or bytes in memory."""
    if isinstance(fp, io.BytesIO):
        return hashlib.sha256(fp.getbuffer()).hexdigest()
    from .file_sources import file_digest
    path = _written_path(fp)
    return file_digest(path) if path is not None else None


def note_read(path: Any, mode: str) -> None:
    """Agent code is opening a file itself, not through Pillow."""
    state = _current.get()
    if state is None or "r" not in mode or not isinstance(path, (str, os.PathLike)):
        return
    from .file_sources import SOURCED_SUFFIXES
    path = Path(os.fspath(path))
    if path.suffix.lower() == ".svg":
        state.drawings.add(path.resolve())
    elif path.suffix.lower() in SOURCED_SUFFIXES:
        state.opened = True


def _note_file(target: Any, keys: tuple[Key, ...]) -> None:
    """Record what the file, or the bytes in memory, just written were made from."""
    state = _current.get()
    if state is None or (not keys and state.opened):
        return  # Made from something opened, perhaps, but which isn't known.
    try:
        from .file_sources import note_bytes, note_written
        if isinstance(target, io.BytesIO):
            # Whatever file these bytes end up in is recognized by its content.
            note_bytes(state.workspace_dir, hashlib.sha256(target.getbuffer()).hexdigest(), keys)
        elif (path := _written_path(target)) is not None:
            if hasattr(target, "flush"):
                target.flush()
            note_written(state.workspace_dir, path, keys)
    except Exception as e:  # A record, never a reason to fail the save.
        log.warning(f"[source-tags] could not record the sources of a saved file: {e}")


def _combining(func):
    """The result carries the tags of every image (or array) passed in."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        result = func(*args, **kwargs)
        keys = _collect((*args, *kwargs.values()))
        if keys:
            # In-place methods (paste, putalpha) return None: the receiver is args[0].
            tag(result if isinstance(result, Image.Image) else args[0], keys)
        return result
    return wrapper


def _install() -> None:
    if getattr(Image, "_stimma_source_tags", False):
        return
    Image._stimma_source_tags = True

    new = Image.Image._new

    @functools.wraps(new)
    def _new(self, im):
        return tag(new(self, im), sources_of(self))
    Image.Image._new = _new

    path_open = Path.open

    @functools.wraps(path_open)
    def _path_open(self, mode="r", *args, **kwargs):
        note_read(self, mode)
        return path_open(self, mode, *args, **kwargs)
    Path.open = _path_open

    opener = Image.open

    @functools.wraps(opener)
    def _open(fp, *args, **kwargs):
        image = opener(fp, *args, **kwargs)
        state = _current.get()
        if state is not None:
            key = _file_key(fp)
            if key:
                state.opened = True
                tag(image, (key,))
        return image
    Image.open = _open

    save = Image.Image.save

    @functools.wraps(save)
    def _save(self, fp, *args, **kwargs):
        if _current.get() is None:
            return save(self, fp, *args, **kwargs)
        appended = list(kwargs.get("append_images") or [])
        if appended:
            kwargs["append_images"] = appended  # A generator can be read only once.
        with untracked():  # Some formats save parts of the image on the way.
            result = save(self, fp, *args, **kwargs)
        _note_file(fp, _collect([self, appended]))
        return result
    Image.Image.save = _save

    to_bytes = Image.Image.tobytes

    @functools.wraps(to_bytes)
    def _tobytes(self, *args, **kwargs):
        return _note_raw(to_bytes(self, *args, **kwargs), sources_of(self))
    Image.Image.tobytes = _tobytes

    for name in ("frombytes", "frombuffer"):
        def reader(mode, size, data, *args, _read=getattr(Image, name), **kwargs):
            # fromarray and Pillow's own conversions pass through here too.
            with _converting():
                image = _read(mode, size, data, *args, **kwargs)
            return image if getattr(_busy, "converting", False) else tag(image, _raw_sources(data))
        setattr(Image, name, functools.wraps(getattr(Image, name))(reader))

    # Operations that build a new image without going through _new, or that
    # mix several images.
    for name in ("paste", "putalpha", "transform"):
        setattr(Image.Image, name, _combining(getattr(Image.Image, name)))
    for name in ("alpha_composite", "blend", "composite", "merge"):
        setattr(Image, name, _combining(getattr(Image, name)))

    from_array = _combining(Image.fromarray)

    @functools.wraps(from_array)
    def _fromarray(*args, **kwargs):
        with _converting():
            return from_array(*args, **kwargs)
    Image.fromarray = _fromarray
    for name in ("add", "add_modulo", "blend", "composite", "darker", "difference", "hard_light",
                 "lighter", "logical_and", "logical_or", "logical_xor", "multiply", "overlay",
                 "screen", "soft_light", "subtract", "subtract_modulo"):
        setattr(ImageChops, name, _combining(getattr(ImageChops, name)))


_install()
