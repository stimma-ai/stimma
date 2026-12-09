"""Agent SDK namespace ``stimma.draw`` for authoring and iterating on prints."""

from __future__ import annotations

import ast
import asyncio
import functools
import inspect
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select

from core.profile_context import get_current_profile
from database import Asset, AssetRevision, MediaItem
from scalable_image_bundle import (
    MAX_NAMED_PALETTES,
    PrintEdits,
    attach_print_edits,
    attach_scalable_source,
    clean_named_palettes,
    doodla_props_to_input_specs,
    list_available_fonts,
    load_print_edits,
    load_scalable_source,
    merge_scalable_props,
    read_pinned_font_snapshots,
    rebased_print_document,
    stored_render_sizing,
)
from scalable_image_worker import (
    DEFAULT_PREVIEW_TIMEOUT,
    DEFAULT_RENDER_TIMEOUT,
    ConfinedRoot,
    close_confined_root,
    open_confined_root_fd,
    open_confined_write_fd,
    read_confined_bytes,
    run_scalable_worker,
    run_with_dup_fd as _to_thread_with_dup_fd,
    unlink_confined_path,
)

from .code_runtime import MediaRecord, ToolResult, _make_workspace_resolver
from .tools.library import save_workspace_file

_FONT_SUFFIXES = frozenset({".ttf", ".otf", ".ttc", ".woff", ".woff2"})
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})


def _resolve_read_path(sdk, path: str | os.PathLike[str]) -> Path:
    resolver = _make_workspace_resolver(
        sdk.workspace_dir,
        getattr(sdk, "project_workspace_dir", None),
        read_only=True,
    )
    return resolver(path)


def _resolve_write_path(sdk, path: str | os.PathLike[str]) -> Path:
    raw = Path(path)
    workspace_root = sdk.workspace_dir.resolve()
    lexical = raw if raw.is_absolute() else (workspace_root / raw)
    if lexical.is_symlink():
        raise PermissionError(f"Refusing to write through symlink: {path}")
    resolver = _make_workspace_resolver(
        sdk.workspace_dir,
        getattr(sdk, "project_workspace_dir", None),
        read_only=False,
    )
    resolved = resolver(path)
    if resolved.is_symlink():
        raise PermissionError(f"Refusing to write through symlink: {path}")
    return resolved


def _write_bytes_confined(root_fd: ConfinedRoot, rel_path: Path, data: bytes, *, exclusive: bool = False) -> None:
    """Write ``data`` to ``rel_path`` relative to a pinned ``root_fd`` without following symlinks."""
    fd = open_confined_write_fd(None, rel_path, mode=0o600, root_fd=root_fd, exclusive=exclusive)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _write_text_confined(root_fd: ConfinedRoot, rel_path: Path, text: str, *, exclusive: bool = False) -> None:
    """Write UTF-8 ``text`` to ``rel_path`` relative to a pinned ``root_fd`` without following symlinks."""
    _write_bytes_confined(root_fd, rel_path, text.encode("utf-8"), exclusive=exclusive)


async def _snapshot_font_files(font_paths: list[Path]) -> list[tuple[str, bytes]]:
    """Read custom font files once before rendering so worker and attachment pin identical bytes."""
    snapshots: list[tuple[str, bytes]] = []
    for p in font_paths:
        if not p.is_file():
            raise FileNotFoundError(f"Font file not found: {p}")
        data = await asyncio.to_thread(p.read_bytes)
        snapshots.append((p.name, data))
    return snapshots


@dataclass
class DrawResult(ToolResult):
    """Rendered print result — a ``ToolResult`` plus layout facts and prop schema."""

    facts: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    dpi: float | None = None
    document_size: tuple[float, float] = (0.0, 0.0)
    physical: bool = False
    props_schema: dict[str, Any] = field(default_factory=dict)


def _annotation_image_kind(node: ast.AST | None) -> str | None:
    """Return ``'image'`` or ``'list[image]'`` if an AST annotation denotes a doodla Image prop."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value.replace("doodla.", "").replace("dd.", "").strip()
        parts = [part.strip() for part in text.split("|") if part.strip() != "None"]
        if len(parts) == 1:
            text = parts[0]
        if text in ("Image", "Layer"):
            return "image"
        m = re.fullmatch(r"(?:list|List|typing\.List)\[(.+)\]", text)
        if m and m.group(1).strip() in ("Image", "Layer"):
            return "list[image]"
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _annotation_image_kind(node.left) or _annotation_image_kind(node.right)
    if isinstance(node, ast.Name) and node.id in ("Image", "Layer"):
        return "image"
    if isinstance(node, ast.Attribute) and node.attr in ("Image", "Layer"):
        return "image"
    if isinstance(node, ast.Subscript):
        base = node.value
        base_name = base.id if isinstance(base, ast.Name) else (base.attr if isinstance(base, ast.Attribute) else "")
        if base_name in ("list", "List") and _annotation_image_kind(node.slice) == "image":
            return "list[image]"
        if base_name == "Optional":
            return _annotation_image_kind(node.slice)
        if base_name == "Union":
            elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            for elt in elts:
                kind = _annotation_image_kind(elt)
                if kind:
                    return kind
    return None


def _is_program_decorator(dec: ast.AST) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name):
        return target.id == "program"
    if isinstance(target, ast.Attribute):
        return target.attr == "program"
    return False


def _detect_image_prop_kinds(source: str, program_name: str | None = None) -> dict[str, str]:
    """Static AST inspection of ``@dd.program`` image prop annotations (zero code execution)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    programs: dict[str, ast.FunctionDef] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and any(_is_program_decorator(d) for d in stmt.decorator_list):
            programs[stmt.name] = stmt
    if not programs:
        return {}
    fn = (
        programs.get(program_name)
        if program_name
        else (next(iter(programs.values())) if len(programs) == 1 else programs.get("main"))
    )
    if fn is None:
        return {}
    all_args = list(fn.args.args[1:]) + list(fn.args.kwonlyargs)
    kinds: dict[str, str] = {}
    for arg in all_args:
        kind = _annotation_image_kind(arg.annotation)
        if kind:
            kinds[arg.arg] = kind
    return kinds


def _parse_program_ref(sdk, file: str | os.PathLike[str]) -> tuple[Path, str, str | None]:
    raw = os.fspath(file)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Provide a workspace .py file path (e.g. 'poster.py').")
    if "\n" in raw or "@dd.program" in raw or "def " in raw:
        raise ValueError(
            "Pass a workspace .py file path to stimma.draw (e.g. 'poster.py'), not inline Python code. "
            "Write the program file first with write_file."
        )
    program_name: str | None = None
    path_str = raw.strip()
    if ":" in path_str:
        # Support "card.py:front" without probing outside the workspace or breaking Windows drive letters
        candidate_path, maybe_name = path_str.rsplit(":", 1)
        if candidate_path and maybe_name.isidentifier():
            exists_as_file = False
            try:
                exists_as_file = _resolve_read_path(sdk, path_str).is_file()
            except PermissionError:
                exists_as_file = False
            if not exists_as_file:
                path_str = candidate_path
                program_name = maybe_name

    resolved = _resolve_read_path(sdk, path_str)
    if not resolved.is_file():
        raise FileNotFoundError(f"Drawing program file not found: {path_str}")
    if resolved.suffix.lower() != ".py":
        raise ValueError(f"Drawing program must be a .py file, got '{resolved.name}'")

    try:
        display_name = resolved.relative_to(sdk.workspace_dir.resolve()).as_posix()
    except ValueError:
        display_name = resolved.name
    return resolved, display_name, program_name


def _resolve_font_paths(sdk, fonts: list[str | os.PathLike[str]] | None) -> list[Path]:
    out: list[Path] = []
    for raw in fonts or []:
        p = _resolve_read_path(sdk, raw)
        if not p.is_file():
            raise FileNotFoundError(f"Font file not found: {raw}")
        if p.suffix.lower() not in _FONT_SUFFIXES:
            raise ValueError(f"Unsupported font file '{p.name}'; expected .ttf, .otf, .ttc, .woff, or .woff2")
        out.append(p)
    return out


async def _resolve_target_media_id(
    sdk,
    target: int | ToolResult | None = None,
    *,
    asset_id: int | None = None,
) -> int:
    if target is not None and asset_id is not None:
        raise ValueError("Pass either a media target or asset_id=..., not both.")
    if target is None and asset_id is None:
        raise ValueError("Provide a media_id/ToolResult target or asset_id=...")

    if asset_id is not None:
        if isinstance(asset_id, bool) or not isinstance(asset_id, int):
            raise TypeError("asset_id must be an int")
        asset = await sdk.session.get(Asset, asset_id)
        if asset is None or asset.current_revision_id is None:
            raise ValueError(f"Asset {asset_id} not found")
        rev = await sdk.session.get(AssetRevision, asset.current_revision_id)
        if rev is None or rev.primary_media_id is None:
            raise ValueError(f"Asset {asset_id} has no primary media")
        return int(rev.primary_media_id)

    if isinstance(target, ToolResult):
        if target.media_id is None:
            raise ValueError("ToolResult has no media_id; call stimma.draw.render() first.")
        return int(target.media_id)
    if isinstance(target, bool) or not isinstance(target, int):
        raise TypeError("Expected a media_id (int) or ToolResult")

    media = await sdk.session.get(MediaItem, target)
    if media is None:
        raise ValueError(f"Media {target} not found")
    return int(media.id)


async def _resolve_single_image_ref(
    sdk,
    value: Any,
    *,
    persist_workspace_file: bool,
) -> tuple[str, int | None]:
    """Resolve an image prop value to ``(staged_file_path, media_id_or_None)``."""
    if isinstance(value, ToolResult):
        if value.media_id is not None:
            media = await sdk.session.get(MediaItem, int(value.media_id))
            if media is not None and media.file_path and Path(media.file_path).is_file():
                return str(Path(media.file_path).resolve()), int(media.id)
        p = _resolve_read_path(sdk, value.path)
        if not p.is_file():
            raise FileNotFoundError(f"Image prop file not found: {value.path}")
        if persist_workspace_file:
            saved_id = await _ingest_input_file(sdk, p)
            media = await sdk.session.get(MediaItem, saved_id)
            return str(Path(media.file_path).resolve()), saved_id
        return str(p), None

    if isinstance(value, dict) and isinstance(value.get("media_id"), int):
        value = int(value["media_id"])

    if isinstance(value, int) and not isinstance(value, bool):
        media = await sdk.session.get(MediaItem, value)
        if media is None or not media.file_path or not Path(media.file_path).is_file():
            raise ValueError(f"Input image media_id={value} is unavailable")
        return str(Path(media.file_path).resolve()), int(media.id)

    if isinstance(value, (str, os.PathLike)):
        p = _resolve_read_path(sdk, value)
        if not p.is_file():
            raise FileNotFoundError(f"Input image file not found: {value}")
        if persist_workspace_file:
            saved_id = await _ingest_input_file(sdk, p)
            media = await sdk.session.get(MediaItem, saved_id)
            return str(Path(media.file_path).resolve()), saved_id
        return str(p), None

    raise TypeError(
        f"Unsupported image prop value of type {type(value).__name__}; "
        f"pass a media_id, ToolResult, or workspace image path."
    )


async def _ingest_input_file(sdk, path: Path) -> int:
    raw = await save_workspace_file(
        session=sdk.session,
        path=str(path),
        workspace_dir=sdk.workspace_dir,
        save_tags=None,
        provenance=None,
        project_id=sdk.project_id,
        metadata_source="agent_v2_tool_input",
        materialize_asset=False,
        chat_id=sdk.chat_id,
    )
    if raw.startswith("Error:"):
        raise RuntimeError(raw)
    parsed = json.loads(raw)
    return int(parsed["media_id"])


def _looks_like_image_value(sdk, value: Any) -> bool:
    if isinstance(value, ToolResult):
        return True
    if isinstance(value, dict) and isinstance(value.get("media_id"), int):
        return True
    if isinstance(value, Path) and value.suffix.lower() in _IMAGE_SUFFIXES:
        return True
    if isinstance(value, str) and Path(value).suffix.lower() in _IMAGE_SUFFIXES:
        try:
            return _resolve_read_path(sdk, value).is_file()
        except Exception:
            return False
    return False


async def _prepare_props(
    sdk,
    source: str,
    program_name: str | None,
    props: dict[str, Any] | None,
    *,
    persist_workspace_files: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Split props into ``(plain_props, staged_images, pinned_media)``."""
    image_kinds = _detect_image_prop_kinds(source, program_name)
    plain_props: dict[str, Any] = {}
    staged_images: dict[str, Any] = {}
    pinned_media: dict[str, Any] = {}

    for key, value in (props or {}).items():
        if value is None:
            plain_props[key] = None
            continue
        kind = image_kinds.get(key)
        is_list_image = kind == "list[image]" or (
            kind is None
            and isinstance(value, (list, tuple))
            and bool(value)
            and all(_looks_like_image_value(sdk, v) for v in value)
        )
        is_single_image = kind == "image" or (kind is None and _looks_like_image_value(sdk, value))

        if is_list_image:
            items = list(value) if isinstance(value, (list, tuple)) else [value]
            paths: list[str] = []
            mids: list[int] = []
            for entry in items:
                p, mid = await _resolve_single_image_ref(
                    sdk, entry, persist_workspace_file=persist_workspace_files
                )
                paths.append(p)
                if mid is not None:
                    mids.append(mid)
            staged_images[key] = paths
            if persist_workspace_files or mids:
                pinned_media[key] = mids
        elif is_single_image:
            p, mid = await _resolve_single_image_ref(
                sdk, value, persist_workspace_file=persist_workspace_files
            )
            staged_images[key] = p
            if mid is not None:
                pinned_media[key] = mid
        else:
            plain_props[key] = value

    return plain_props, staged_images, pinned_media


def _reserve_unique_workspace_png(
    root_fd: ConfinedRoot,
    workspace_root: Path,
    stem: str,
    subdir: str | None = None,
) -> tuple[Path, Path]:
    """Atomically reserve a unique workspace PNG path via ``O_CREAT | O_EXCL`` relative to ``root_fd``."""
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "drawing"
    prefix = Path(subdir) if subdir else Path()
    candidates = [prefix / f"{safe_stem}.png"] + [
        prefix / f"{safe_stem}_{uuid.uuid4().hex[:8]}.png" for _ in range(32)
    ]
    for rel_path in candidates:
        try:
            fd = open_confined_write_fd(None, rel_path, mode=0o600, root_fd=root_fd, exclusive=True)
        except FileExistsError:
            continue
        os.close(fd)
        return workspace_root / rel_path, rel_path
    raise RuntimeError(f"Could not allocate unique workspace PNG path for '{safe_stem}'")


@functools.lru_cache(maxsize=1)
def _load_doodla_ops() -> tuple[dict[str, Any], ...]:
    """Load public doodla operation specifications once (thread-safe, no stdout capture)."""
    import doodla as dd

    return tuple(dd.ops())


def _rewrite_help_refs(text: str) -> str:
    return re.sub(r"\b(?:doodla|dd)\.help\(", "stimma.draw.help(", text)


def _format_op_signature(op: dict[str, Any]) -> str | None:
    """Return the public Python signature for an op, including wrapper-added keywords."""
    op_name = str(op.get("name") or "")
    if not op_name:
        return None
    try:
        import doodla as dd
    except ImportError:
        return None
    if "." in op_name:
        owner, method_name = op_name.split(".", 1)
        owner_cls = next(
            (
                getattr(dd, attr)
                for attr in dir(dd)
                if attr.lower() == owner.lower() and isinstance(getattr(dd, attr), type)
            ),
            None,
        )
        if owner_cls is None:
            return None
        fn = getattr(owner_cls, method_name, None)
        if not callable(fn):
            return None
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return None
        params = [param for pname, param in sig.parameters.items() if pname != "self"]
        return f"{op_name}{sig.replace(parameters=params)}"

    kind = str(op.get("kind") or "")
    order = (
        (("dd.", dd), ("p.", dd.Canvas))
        if kind in ("constructor", "field")
        else (("p.", dd.Canvas), ("dd.", dd))
    )
    for prefix, container in order:
        fn = getattr(container, op_name, None)
        if not callable(fn):
            continue
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            continue
        if prefix == "p.":
            params = [param for pname, param in sig.parameters.items() if pname != "self"]
            sig = sig.replace(parameters=params)
        return f"{prefix}{op_name}{sig}"
    return None


def _format_help_param(param: dict[str, Any]) -> str:
    name = str(param.get("name", ""))
    kind = str(param.get("kind") or "any")
    parts: list[str] = []
    choices = param.get("choices")
    if choices:
        parts.append(" | ".join(repr(c) for c in choices))
    else:
        parts.append(kind)
    if param.get("required"):
        parts.append("required")
    elif param.get("default") is not None:
        parts.append(f"default {param['default']!r}")
    rng = param.get("range")
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        lo = f"{rng[0]:g}" if isinstance(rng[0], (int, float)) else str(rng[0])
        hi = f"{rng[1]:g}" if isinstance(rng[1], (int, float)) else str(rng[1])
        parts.append(f"range {lo}..{hi}")
    header = f"    {name} ({', '.join(parts)})"
    doc = _rewrite_help_refs((param.get("doc") or "").strip())
    return f"{header}: {doc}" if doc else header


def _first_doc_line(doc: str) -> str:
    for line in (doc or "").splitlines():
        line = line.strip()
        if line:
            return _rewrite_help_refs(line)
    return ""


def _format_op_help(op: dict[str, Any], family_ops: list[dict[str, Any]]) -> str:
    name = str(op.get("name", ""))
    family = str(op.get("family", ""))
    kind = str(op.get("kind", ""))
    tag = f"{family} {kind}".strip()
    lines = [f"{name}  [{tag}]" if tag else name]
    signature = _format_op_signature(op)
    if signature:
        lines.append(f"Signature: {signature}")
    doc = _rewrite_help_refs((op.get("doc") or "").strip())
    if doc:
        lines.append(doc)
    params = op.get("params") or []
    if params:
        lines.append("")
        lines.append("Parameters:")
        for param in params:
            lines.append(_format_help_param(param))
    siblings = [str(o["name"]) for o in family_ops if o.get("name") != name]
    if siblings:
        lines.append("")
        lines.append(f"Related in '{family}': {', '.join(siblings)}")
    return "\n".join(lines)


def _format_family_help(family: str, family_ops: list[dict[str, Any]]) -> str:
    lines = [f"{family} family ({len(family_ops)} ops):", ""]
    for op in family_ops:
        name = str(op.get("name", ""))
        kind = str(op.get("kind", ""))
        summary = _first_doc_line(str(op.get("doc") or ""))
        if len(summary) > 120:
            summary = summary[:117].rstrip() + "..."
        prefix = f"  {name} [{kind}]" if kind else f"  {name}"
        lines.append(f"{prefix} — {summary}" if summary else prefix)
    if family_ops:
        lines.append("")
        lines.append(f'Call stimma.draw.help("{family_ops[0]["name"]}") for full parameters and examples.')
    return "\n".join(lines)


_BUBBLE_TOPICS = {"bubble", "bubbles", "bubble_path", "speech_bubble", "speech_bubbles", "thought_bubble"}


def _format_bubble_help() -> str | None:
    """Docs for speech and thought bubbles, which are canvas helpers rather than registered ops."""
    try:
        import doodla as dd
    except ImportError:
        return None
    method = getattr(getattr(dd, "Canvas", None), "bubble", None)
    path_fn = getattr(dd, "bubble_path", None)
    if not callable(method) or not callable(path_fn):
        return None
    out = ["bubbles  [speech and thought bubbles]", ""]
    for label, fn, drop_self in (("p.bubble", method, True), ("dd.bubble_path", path_fn, False)):
        try:
            sig = inspect.signature(fn)
            if drop_self:
                sig = sig.replace(parameters=[v for k, v in sig.parameters.items() if k != "self"])
            out.append(f"Signature: {label}{sig}")
        except (TypeError, ValueError):
            out.append(f"Signature: {label}(...)")
        out.append(inspect.cleandoc(fn.__doc__ or ""))
        out.append("")
    return _rewrite_help_refs("\n".join(out).rstrip())


def _format_ops_overview(by_family: dict[str, list[dict[str, Any]]]) -> str:
    lines = ["Drawing operations by family:", ""]
    for family in sorted(by_family):
        names = ", ".join(str(o["name"]) for o in by_family[family])
        lines.append(f"  {family}: {names}")
    if _format_bubble_help() is not None:
        lines.append("  bubbles: bubble, bubble_path (speech and thought bubbles; stimma.draw.help(\"bubble\"))")
    lines.append("")
    lines.append(
        'Call stimma.draw.help("<op_or_family>") for parameters and examples '
        '(e.g. stimma.draw.help("smoke"), stimma.draw.help("text_field"), stimma.draw.help("growth")), '
        'and stimma.draw.help("conventions") for the argument names every family shares.'
    )
    return "\n".join(lines)


def _format_conventions_help() -> str | None:
    """The argument names every drawing family shares, from the library's own reference."""
    try:
        from doodla import docs
    except ImportError:
        return None
    text = getattr(docs, "CONVENTIONS", None)
    if not text:
        return None
    return _rewrite_help_refs(text.replace("## Conventions\n\n", "", 1).strip())


def _check_palettes_shape(palettes: Any) -> None:
    """Fail before rendering when ``palettes`` is not ``[{name, colors: {prop: hex}}]``."""
    if palettes is None:
        return
    if not isinstance(palettes, (list, tuple)):
        raise TypeError("palettes must be a list like [{'name': 'Dusk', 'colors': {'sky': '#1d2b53'}}]")
    if len(palettes) > MAX_NAMED_PALETTES:
        raise ValueError(f"At most {MAX_NAMED_PALETTES} palettes, got {len(palettes)}")
    for entry in palettes:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not isinstance(entry.get("colors"), dict):
            raise ValueError("Each palette must be {'name': str, 'colors': {color_prop: '#rrggbb'}}")


class StimmaDrawAPI:
    """``stimma.draw`` — preview, render, re-render, and fetch prints."""

    def __init__(self, sdk) -> None:
        self._sdk = sdk
        self._db_lock = asyncio.Lock()

    def fonts(self) -> list[dict[str, Any]]:
        """List available bundled font families (sync — no await needed)."""
        return list_available_fonts()

    def palette_ideas(self, colors: int = 3, count: int = 8) -> list[dict[str, Any]]:
        """Random palettes of exactly ``colors`` colors from the installed palette library (sync)."""
        from palette_library import random_palettes

        if isinstance(colors, bool) or not isinstance(colors, int) or colors < 1:
            raise ValueError("colors must be a positive int")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a positive int")
        return random_palettes(colors=colors, count=min(count, 50), profile_id=get_current_profile())

    def help(self, topic: str | None = None) -> str:
        """Inspect available drawing operations, families, parameters, and examples (sync)."""
        try:
            ops = _load_doodla_ops()
        except ImportError:
            return "The drawing library is unavailable in this environment."

        by_family: dict[str, list[dict[str, Any]]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        for op in ops:
            family = str(op.get("family") or "other")
            by_family.setdefault(family, []).append(op)
            op_name = str(op.get("name") or "")
            if op_name:
                by_name[op_name.lower()] = op

        if topic is None or not str(topic).strip():
            return _format_ops_overview(by_family)

        raw = str(topic).strip()
        key = raw.lower()
        if key.startswith("family:"):
            fam_key = key.split(":", 1)[1].strip()
            if fam_key in by_family:
                return _format_family_help(fam_key, by_family[fam_key])

        op = by_name.get(key)
        if op is not None:
            family = str(op.get("family") or "other")
            return _format_op_help(op, by_family.get(family, []))

        if key in by_family:
            return _format_family_help(key, by_family[key])

        if key in ("conventions", "convention", "names", "vocabulary"):
            conventions = _format_conventions_help()
            if conventions is not None:
                return conventions

        if key.removeprefix("family:").strip() in _BUBBLE_TOPICS:
            bubble_doc = _format_bubble_help()
            if bubble_doc is not None:
                return bubble_doc

        all_families = sorted(by_family)
        return (
            f"Unknown drawing topic: {raw!r}.\n"
            f"Families: {', '.join(all_families)}\n"
            'Call stimma.draw.help() for the full index or stimma.draw.help("<family>") to browse a family.'
        )

    async def preview(
        self,
        file: str | os.PathLike[str],
        props: dict[str, Any] | None = None,
        *,
        seed: int | None = None,
        t: float | None = None,
        width: int | None = None,
        height: int | None = None,
        dpi: float | None = None,
        long_edge: int | None = None,
        region: tuple[float, float, float, float] | None = None,
        only: str | None = None,
        out: str | os.PathLike[str] | None = None,
        fonts: list[str | os.PathLike[str]] | None = None,
        bleed: float | bool | None = None,
    ) -> DrawResult:
        """Render a fast workspace preview (not saved to the library) with layout facts.

        ``bleed=True`` (0.125 in) or a bleed in inches previews the press-ready render:
        the picture reaches past the trim by the bleed and the facts check it."""
        if bleed is True:
            bleed = 0.125
        elif bleed is False:
            bleed = None
        prog_path, display_name, program_name = _parse_program_ref(self._sdk, file)
        source = await asyncio.to_thread(prog_path.read_text, encoding="utf-8")
        font_paths = _resolve_font_paths(self._sdk, fonts)
        font_snapshots = await _snapshot_font_files(font_paths)
        async with self._db_lock:
            plain_props, staged_images, _ = await _prepare_props(
                self._sdk, source, program_name, props, persist_workspace_files=False
            )

        workspace_root = self._sdk.workspace_dir.resolve()
        root_fd = open_confined_root_fd(self._sdk.workspace_dir)
        reserved = False
        rel_out: Path | None = None
        try:
            if out is not None:
                out_path = _resolve_write_path(self._sdk, out)
                try:
                    rel_out = out_path.relative_to(workspace_root)
                except ValueError as exc:
                    raise PermissionError(f"Output path escapes workspace: {out}") from exc
            else:
                out_path, rel_out = _reserve_unique_workspace_png(
                    root_fd, workspace_root, f"{prog_path.stem}_preview", subdir=".draw_previews"
                )
                reserved = True

            try:
                resp = await run_scalable_worker(
                    {
                        "mode": "preview",
                        "program_source": source,
                        "filename": display_name,
                        "program_name": program_name,
                        "props": plain_props,
                        "staged_images": staged_images,
                        "pinned_fonts": [{"filename": name, "data": data} for name, data in font_snapshots],
                        "seed": seed,
                        "t": t,
                        "width": width,
                        "height": height,
                        "dpi": dpi,
                        "long_edge": long_edge,
                        "region": list(region) if region is not None else None,
                        "only": only,
                        "bleed_in": float(bleed) if bleed is not None else None,
                        "format": "png",
                        "facts": True,
                        "output_path": str(out_path),
                        "output_root_fd": root_fd,
                        "output_rel_path": rel_out.as_posix(),
                    },
                    timeout=DEFAULT_PREVIEW_TIMEOUT,
                )
            except BaseException:
                if reserved and rel_out is not None:
                    unlink_confined_path(root_fd, rel_out)
                raise
        finally:
            close_confined_root(root_fd)

        return DrawResult(
            path=rel_out,
            width=resp["width"],
            height=resp["height"],
            seed=resp["seed"],
            tool_name="scalable_image",
            parameters=resp.get("resolved_props") or {},
            duration_ms=int(round((resp.get("timings") or {}).get("total_ms", 0))),
            media_id=None,
            task_type="scalable_image",
            facts=resp.get("facts") or {},
            warnings=resp.get("warnings") or [],
            dpi=resp.get("dpi"),
            document_size=(float(resp["document_width"]), float(resp["document_height"])),
            physical=bool(resp.get("physical", False)),
            props_schema=doodla_props_to_input_specs(resp.get("dd_props") or []),
        )

    async def render(
        self,
        file: str | os.PathLike[str],
        props: dict[str, Any] | None = None,
        *,
        seed: int | None = None,
        t: float | None = None,
        width: int | None = None,
        height: int | None = None,
        dpi: float | None = None,
        long_edge: int | None = None,
        fonts: list[str | os.PathLike[str]] | None = None,
        tags: list[str] | None = None,
        palettes: list[dict[str, Any]] | None = None,
    ) -> DrawResult:
        """Render a print, save it to the library with its source bundle, and return a DrawResult."""
        _check_palettes_shape(palettes)
        prog_path, display_name, program_name = _parse_program_ref(self._sdk, file)
        source = await asyncio.to_thread(prog_path.read_text, encoding="utf-8")
        font_paths = _resolve_font_paths(self._sdk, fonts)
        font_snapshots = await _snapshot_font_files(font_paths)
        async with self._db_lock:
            plain_props, staged_images, pinned_media = await _prepare_props(
                self._sdk, source, program_name, props, persist_workspace_files=True
            )

        return await self._render_and_persist(
            source=source,
            display_name=display_name,
            program_name=program_name,
            stem=prog_path.stem,
            plain_props=plain_props,
            staged_images=staged_images,
            pinned_media=pinned_media,
            font_snapshots=font_snapshots,
            seed=seed,
            t=t,
            width=width,
            height=height,
            dpi=dpi,
            long_edge=long_edge,
            tags=tags,
            extra_source_media_ids=[],
            palettes=palettes,
            palettes_strict=True,
        )

    async def rerender(
        self,
        target: int | ToolResult | None = None,
        props: dict[str, Any] | None = None,
        *,
        asset_id: int | None = None,
        seed: int | None = None,
        t: float | None = None,
        width: int | None = None,
        height: int | None = None,
        dpi: float | None = None,
        long_edge: int | None = None,
        tags: list[str] | None = None,
        palettes: list[dict[str, Any]] | None = None,
    ) -> DrawResult:
        """Re-render an existing print with updated props, seed, or dimensions.

        ``palettes`` replaces the named palettes; left out, the source's carry forward.
        A print edited in the image editor keeps its edits: they replay over the new render.
        """
        _check_palettes_shape(palettes)
        async with self._db_lock:
            target_media_id = await _resolve_target_media_id(self._sdk, target, asset_id=asset_id)
            edits = await load_print_edits(self._sdk.session, target_media_id, get_current_profile())
            source_media_id = edits.print_media_id if edits is not None else target_media_id
            loaded = await load_scalable_source(self._sdk.session, source_media_id, get_current_profile())
            if loaded is None:
                raise ValueError(f"Media {target_media_id} is not a print.")

            bundle = loaded.bundle
            source = str(bundle["program_source"])
            display_name = str(bundle.get("filename") or "program.py")
            program_name = bundle.get("program_name")

            # Start from stored non-image props + stored pinned media, then apply overrides.
            ov_plain: dict[str, Any] = {}
            ov_staged: dict[str, Any] = {}
            ov_pinned: dict[str, Any] = {}
            if props:
                ov_plain, ov_staged, ov_pinned = await _prepare_props(
                    self._sdk, source, program_name, props, persist_workspace_files=True
                )
            merged_plain, merged_staged, merged_pinned = merge_scalable_props(
                loaded, ov_plain, ov_staged, ov_pinned
            )

            effective_seed = bundle.get("seed") if seed is None else seed
            effective_t = bundle.get("t") if t is None else t
            if all(x is None for x in (width, height, dpi, long_edge)):
                source_media = await self._sdk.session.get(MediaItem, source_media_id)
                sizing = stored_render_sizing(bundle, source_media.width if source_media else None)
                width = sizing.get("width")
                height = sizing.get("height")
                dpi = sizing.get("dpi")
                long_edge = sizing.get("long_edge")

        font_snapshots = await read_pinned_font_snapshots(loaded)
        carry_palettes = palettes is None
        effective_palettes = bundle.get("palettes") if carry_palettes else palettes
        if edits is not None:
            from print_replay import ensure_window
            ensure_window()

        rendered = await self._render_and_persist(
            source=source,
            display_name=display_name,
            program_name=program_name,
            stem=Path(display_name).stem,
            plain_props=merged_plain,
            staged_images=merged_staged,
            pinned_media=merged_pinned,
            font_snapshots=font_snapshots,
            seed=effective_seed,
            t=effective_t,
            width=width,
            height=height,
            dpi=dpi,
            long_edge=long_edge,
            tags=tags,
            extra_source_media_ids=[source_media_id],
            palettes=effective_palettes,
            palettes_strict=not carry_palettes,
        )
        if edits is None:
            return rendered
        return await self._replay_print_edits(edits, rendered, tags=tags)

    async def _replay_print_edits(self, edits: PrintEdits, rendered: DrawResult, *, tags: list[str] | None) -> DrawResult:
        """Replay an edited print's stack over its new base render and save that as the result."""
        from asset_service import AssetServiceError, acquire_media_owner
        from print_replay import replay_in_app
        from routes.media import IMAGE_EDITOR_TOOL_ID

        workspace_root = self._sdk.workspace_dir.resolve()
        root_fd = open_confined_root_fd(self._sdk.workspace_dir)
        try:
            base_rel = Path(rendered.path)
            try:
                png_bytes = await replay_in_app(edited_media_id=edits.media_id, base_media_id=rendered.media_id)
            except BaseException:
                unlink_confined_path(root_fd, base_rel)
                raise
            out_path, rel_path = _reserve_unique_workspace_png(root_fd, workspace_root, f"{base_rel.stem}_edited")
            try:
                await _to_thread_with_dup_fd(_write_bytes_confined, root_fd, rel_path, png_bytes)
                async with self._db_lock:
                    base = await self._sdk.session.get(MediaItem, rendered.media_id)
                    document = rebased_print_document(edits.document, base)

                    async def _attach_edits(db_session, media_item: MediaItem) -> None:
                        await attach_print_edits(
                            db_session,
                            media=media_item,
                            profile_id=get_current_profile(),
                            print_media_id=base.id,
                            working_document_id=edits.working_document_id,
                            document=document,
                            payloads=edits.payloads,
                        )
                        try:
                            # The editor moves onto this render when it next opens the asset.
                            await acquire_media_owner(
                                db_session,
                                media_id=base.id,
                                root_kind="working_document",
                                root_id=str(edits.working_document_id),
                                role="print_base",
                                idempotency_key=f"print-base:{edits.working_document_id}:{base.id}",
                            )
                        except AssetServiceError:
                            pass

                    saved_raw = await save_workspace_file(
                        session=self._sdk.session,
                        path=str(out_path),
                        workspace_dir=self._sdk.workspace_dir,
                        save_tags=tags,
                        provenance={
                            "tool_id": IMAGE_EDITOR_TOOL_ID,
                            "task_type": "image-to-image",
                            "source_inputs": [{"media_id": base.id, "role": "source_image"}],
                        },
                        project_id=self._sdk.project_id,
                        metadata_source="agent_v2_draw",
                        materialize_asset=False,
                        sources=[base.id],
                        chat_id=self._sdk.chat_id,
                        before_commit=_attach_edits,
                        source_bytes=png_bytes,
                    )
                if saved_raw.startswith("Error:"):
                    raise RuntimeError(saved_raw)
                media_id = int(json.loads(saved_raw)["media_id"])
            except BaseException:
                unlink_confined_path(root_fd, rel_path)
                raise
            # The bare base render is in the library for the stack; the workspace keeps the result.
            unlink_confined_path(root_fd, base_rel)
        finally:
            close_confined_root(root_fd)

        from PIL import Image
        import io
        with Image.open(io.BytesIO(png_bytes)) as img:
            width, height = img.size
        result = DrawResult(
            path=rel_path,
            width=width,
            height=height,
            seed=rendered.seed,
            tool_name=rendered.tool_name,
            parameters=rendered.parameters,
            duration_ms=rendered.duration_ms,
            media_id=media_id,
            task_type=rendered.task_type,
            input_media_ids=[rendered.media_id],
            facts=rendered.facts,
            warnings=rendered.warnings,
            dpi=rendered.dpi,
            document_size=rendered.document_size,
            physical=rendered.physical,
            props_schema=rendered.props_schema,
        )
        results = self._sdk._tool_results
        if rendered in results:
            results[results.index(rendered)] = result
        else:
            results.append(result)
        return result

    async def fetch(
        self,
        target: int | ToolResult | None = None,
        dest: str | os.PathLike[str] | None = None,
        *,
        asset_id: int | None = None,
    ) -> dict[str, Any]:
        """Extract a print's stored .py program and pinned fonts into the workspace for editing."""
        async with self._db_lock:
            source_media_id = await _resolve_target_media_id(self._sdk, target, asset_id=asset_id)
            loaded = await load_scalable_source(self._sdk.session, source_media_id, get_current_profile())
            if loaded is None:
                raise ValueError(f"Media {source_media_id} is not a print.")
            source_media = await self._sdk.session.get(MediaItem, source_media_id)

        bundle = loaded.bundle
        workspace_root = self._sdk.workspace_dir.resolve()
        raw_name = str(bundle.get("filename") or f"{bundle.get('program_name') or 'drawing'}.py")
        base_name = Path(raw_name.replace("\\", "/")).name
        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base_name).stem).strip("._-") or "drawing"
        default_name = f"{safe_stem}.py"

        root_fd = open_confined_root_fd(self._sdk.workspace_dir)
        try:
            if dest is not None:
                dest_path = _resolve_write_path(self._sdk, dest)
                try:
                    rel_dest = dest_path.relative_to(workspace_root)
                except ValueError as exc:
                    raise PermissionError(f"Destination escapes workspace: {dest_path}") from exc
                await _to_thread_with_dup_fd(_write_text_confined, root_fd, rel_dest, str(bundle["program_source"]))
            else:
                rel_dest = None
                candidates = [
                    Path(default_name),
                    Path(f"{safe_stem}_{source_media_id}.py"),
                    *[Path(f"{safe_stem}_{source_media_id}_{uuid.uuid4().hex[:8]}.py") for _ in range(16)],
                ]
                for cand in candidates:
                    try:
                        await _to_thread_with_dup_fd(
                            _write_text_confined, root_fd, cand, str(bundle["program_source"]), exclusive=True
                        )
                        rel_dest = cand
                        break
                    except FileExistsError:
                        continue
                if rel_dest is None:
                    raise RuntimeError(f"Could not allocate unique workspace path for '{default_name}'")

            extracted_fonts: list[str] = []
            used_font_names: set[str] = set()
            for idx, font_entry in enumerate(loaded.pinned_fonts):
                src_font = Path(str(font_entry.get("path") or ""))
                if not src_font.is_file():
                    continue
                raw_fname = Path(str(font_entry.get("filename") or src_font.name).replace("\\", "/")).name
                suffix = Path(raw_fname).suffix.lower()
                if suffix not in _FONT_SUFFIXES:
                    suffix = ".ttf"
                font_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(raw_fname).stem).strip("._-") or f"font_{idx}"
                safe_font_name = f"{font_stem}{suffix}"
                if safe_font_name in used_font_names:
                    safe_font_name = f"{font_stem}_{idx}{suffix}"
                used_font_names.add(safe_font_name)
                rel_font = Path(".draw_fonts") / str(source_media_id) / safe_font_name
                font_bytes = await asyncio.to_thread(src_font.read_bytes)
                await _to_thread_with_dup_fd(_write_bytes_confined, root_fd, rel_font, font_bytes)
                extracted_fonts.append(rel_font.as_posix())
        finally:
            close_confined_root(root_fd)

        pinned_media = dict(bundle.get("pinned_media") or {})
        merged_props = {**(bundle.get("props") or {}), **pinned_media}
        prog_name = bundle.get("program_name")
        ref_str = f"{rel_dest.as_posix()}:{prog_name}" if prog_name else rel_dest.as_posix()

        sizing = stored_render_sizing(bundle, source_media.width if source_media else None)

        return MediaRecord({
            "path": rel_dest.as_posix(),
            "ref": ref_str,
            "media_id": source_media_id,
            "program_name": prog_name,
            "props": merged_props,
            "pinned_media": pinned_media,
            "props_schema": bundle.get("props_schema") or {},
            "fonts": extracted_fonts,
            "seed": bundle.get("seed", 0),
            "t": bundle.get("t", 0.0),
            "sizing": sizing,
            "width": int(source_media.width) if source_media and source_media.width else None,
            "height": int(source_media.height) if source_media and source_media.height else None,
            "document_size": [bundle.get("document_width"), bundle.get("document_height")],
            "physical": bool(bundle.get("physical", False)),
            "default_dpi": bundle.get("default_dpi"),
            "palettes": bundle.get("palettes") or [],
            "palette": bundle.get("palette"),
        })

    async def _render_and_persist(
        self,
        *,
        source: str,
        display_name: str,
        program_name: str | None,
        stem: str,
        plain_props: dict[str, Any],
        staged_images: dict[str, Any],
        pinned_media: dict[str, Any],
        font_snapshots: list[tuple[str, bytes]],
        seed: int | None,
        t: float | None,
        width: int | None,
        height: int | None,
        dpi: float | None,
        long_edge: int | None,
        tags: list[str] | None,
        extra_source_media_ids: list[int],
        palettes: list[dict[str, Any]] | None = None,
        palettes_strict: bool = True,
    ) -> DrawResult:
        workspace_root = self._sdk.workspace_dir.resolve()
        render_sizing = {
            k: v
            for k, v in (("width", width), ("height", height), ("dpi", dpi), ("long_edge", long_edge))
            if v is not None
        }
        root_fd = open_confined_root_fd(self._sdk.workspace_dir)
        rel_path: Path | None = None
        try:
            out_path, rel_path = _reserve_unique_workspace_png(root_fd, workspace_root, stem)
            try:
                started = time.perf_counter()
                resp = await run_scalable_worker(
                    {
                        "mode": "render",
                        "program_source": source,
                        "filename": display_name,
                        "program_name": program_name,
                        "props": plain_props,
                        "staged_images": staged_images,
                        "pinned_fonts": [{"filename": name, "data": data} for name, data in font_snapshots],
                        "seed": seed,
                        "t": t,
                        "width": width,
                        "height": height,
                        "dpi": dpi,
                        "long_edge": long_edge,
                        "format": "png",
                        "facts": True,
                        "output_path": str(out_path),
                        "output_root_fd": root_fd,
                        "output_rel_path": rel_path.as_posix(),
                    },
                    timeout=DEFAULT_RENDER_TIMEOUT,
                )
                render_cost = {
                    "ms": int(round((time.perf_counter() - started) * 1000)),
                    "width": int(resp["width"]),
                    "height": int(resp["height"]),
                }
                clean_palettes = clean_named_palettes(
                    palettes,
                    doodla_props_to_input_specs(resp.get("dd_props") or []),
                    strict=palettes_strict,
                )
                png_bytes = await _to_thread_with_dup_fd(read_confined_bytes, root_fd, rel_path)

                # Build lineage inputs from pinned image props + optional rerender parent.
                source_inputs: list[dict[str, Any]] = []
                input_media_ids: list[int] = []
                seen_ids: set[int] = set()
                for prop_name, ref in pinned_media.items():
                    mids = ref if isinstance(ref, list) else ([ref] if ref is not None else [])
                    for mid in mids:
                        mid_int = int(mid)
                        source_inputs.append({"media_id": mid_int, "role": f"prop:{prop_name}"})
                        if mid_int not in seen_ids:
                            seen_ids.add(mid_int)
                            input_media_ids.append(mid_int)
                for extra_id in extra_source_media_ids:
                    if extra_id not in seen_ids:
                        seen_ids.add(extra_id)
                        input_media_ids.append(extra_id)
                        source_inputs.append({"media_id": extra_id, "role": "rerender_source"})

                resolved_params = dict(resp.get("resolved_props") or {})
                resolved_params["program_name"] = resp.get("program_name")
                if resp.get("dpi") is not None:
                    resolved_params["dpi"] = resp["dpi"]

                provenance = {
                    "tool_id": "scalable_image",
                    "task_type": "scalable_image",
                    "seed": resp["seed"],
                    "parameters": resolved_params,
                    "source_inputs": source_inputs,
                    "source_media_ids": input_media_ids,
                }

                async def _attach_bundle(db_session, media_item: MediaItem) -> None:
                    await attach_scalable_source(
                        db_session,
                        media=media_item,
                        profile_id=get_current_profile(),
                        program_source=source,
                        filename=display_name,
                        worker_result=resp,
                        pinned_media=pinned_media,
                        font_snapshots=font_snapshots,
                        render_sizing=render_sizing,
                        palettes=clean_palettes,
                        render_cost=render_cost,
                    )

                async with self._db_lock:
                    saved_raw = await save_workspace_file(
                        session=self._sdk.session,
                        path=str(out_path),
                        workspace_dir=self._sdk.workspace_dir,
                        save_tags=tags,
                        provenance=provenance,
                        project_id=self._sdk.project_id,
                        metadata_source="agent_v2_draw",
                        materialize_asset=False,
                        sources=input_media_ids or None,
                        chat_id=self._sdk.chat_id,
                        before_commit=_attach_bundle,
                        source_bytes=png_bytes,
                    )
                if saved_raw.startswith("Error:"):
                    raise RuntimeError(saved_raw)
                saved_info = json.loads(saved_raw)
                media_id = int(saved_info["media_id"])
            except BaseException:
                if rel_path is not None:
                    unlink_confined_path(root_fd, rel_path)
                raise
        finally:
            close_confined_root(root_fd)

        draw_result = DrawResult(
            path=rel_path,
            width=resp["width"],
            height=resp["height"],
            seed=resp["seed"],
            tool_name="scalable_image",
            parameters=resolved_params,
            duration_ms=int(round((resp.get("timings") or {}).get("total_ms", 0))),
            media_id=media_id,
            task_type="scalable_image",
            input_media_ids=input_media_ids,
            facts=resp.get("facts") or {},
            warnings=resp.get("warnings") or [],
            dpi=resp.get("dpi"),
            document_size=(float(resp["document_width"]), float(resp["document_height"])),
            physical=bool(resp.get("physical", False)),
            props_schema=doodla_props_to_input_specs(resp.get("dd_props") or []),
        )
        self._sdk._tool_results.append(draw_result)
        return draw_result
