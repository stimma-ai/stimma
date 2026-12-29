"""Filesystem projection of the STP tool catalog.

The agent was trained to explore a filesystem with read/grep/glob and to act by
running code. Historically the main agent discovered tools through an RPC funnel
(``list_task_types`` -> ``list_tools`` -> ``get_schema`` -> ``search_options``)
whose results evaporated into the transcript, and called them through three
different shapes. That is illegible to a code model, so it guessed.

This module projects the *entire* tool catalog into the workspace as a read-only
``.stimma/`` tree of body-less, typed Python stubs — one file per (tool, task
type) — plus an importable runtime namespace with the *identical* signature. The
stub you ``cat`` is generated from the same manifest that binds the function you
``await``, so they can never drift.

Two consumers, one source of truth (:func:`build_manifest`):

* :func:`materialize_tool_fs` writes the readable ``.stimma/`` tree.
* :func:`build_tools_namespace` builds the live ``stimma.tools.<task>`` modules
  injected into the ``run_code`` / ``run_file`` sandbox.

Both compute names with the same helpers, so ``.stimma/tools/text-to-image/
flux_klein_9b.py`` and ``from stimma.tools.text_to_image import flux_klein_9b``
always refer to the same tool.
"""

from __future__ import annotations

import hashlib
import json
import keyword
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from core.logging import get_logger
from tool_provider_identity import STIMMA_TOOL_PROVIDER_DISPLAY_NAME

log = get_logger(__name__)

# Enums with more than this many options are not inlined into the signature.
# Most enums are small (~20 samplers); only pathological catalogs (thousands of
# loras/checkpoints) hit this and get spilled to a greppable ``.stimma/enums``
# file referenced from the docstring.
ENUM_INLINE_THRESHOLD = 100

# Bumped whenever stub *rendering* changes (not just the catalog). Folded into the
# materialization fingerprint so a logic change refreshes already-cached .stimma/
# trees, instead of waiting for a provider/schema change to invalidate them.
_RENDERER_VERSION = 8

# Params the model should not fill in unprompted. Shown in the signature with
# their default, grouped under one docstring line rather than hidden — the agent
# can see they exist without being tempted to override them.
_AUTO_DEFAULT_PARAMS = ("steps", "cfg", "guidance", "sampler", "scheduler")

_CONTROLNET_DESCRIPTIONS = {
    "canny": "edge detection — preserves outlines/boundaries",
    "depth": "depth — preserves spatial layout, fg/bg separation",
    "lineart": "line art extraction — basic structural lines",
    "lineart_realistic": "realistic line art — best for photographic sources",
    "lineart_anime": "anime line art — optimized for illustration",
    "pose": "body pose — preserves posture/body position",
    "pose_hands": "pose with hands — body position plus hand skeleton",
}


# ── naming ──────────────────────────────────────────────────────────────────

def module_for_task(task_type: str) -> str:
    """``text-to-image`` -> ``text_to_image`` (a valid Python module name)."""
    name = re.sub(r"[^0-9a-zA-Z]+", "_", task_type or "misc").strip("_").lower()
    if not name:
        name = "misc"
    if name[0].isdigit():
        name = f"t_{name}"
    return name


_PROVIDER_LABELS = {
    "comfyui": "ComfyUI (local)",
    "stimma-cloud": STIMMA_TOOL_PROVIDER_DISPLAY_NAME,
    "builtin": "built-in",
}


def _provider_label(tool_id: str) -> str:
    """Human label for a tool's provider, derived from its id prefix.

    The provider prefix is dropped from the readable function name, so the
    local-vs-cloud distinction would otherwise survive only in the buried
    ``tool_id:`` docstring line. Surfacing it in the title lets a grep over the
    catalog tell e.g. ``comfyui:flux-klein-9b`` (local, free) apart from
    ``stimma-cloud:flux2-klein-9b`` (cloud) at a glance.
    """
    prefix = tool_id.split(":", 1)[0] if ":" in tool_id else ""
    if not prefix:
        return ""
    return _PROVIDER_LABELS.get(prefix.lower(), prefix)


def _base_pyname(tool_id: str) -> str:
    """Derive a readable function name from a tool_id.

    Drops the provider prefix for readability (``comfyui:flux-klein-9b`` ->
    ``flux_klein_9b``); collisions within a task module are disambiguated by
    :func:`build_manifest`, never silently.
    """
    local = tool_id.split(":", 1)[1] if ":" in tool_id else tool_id
    name = re.sub(r"[^0-9a-zA-Z]+", "_", local).strip("_").lower()
    if not name:
        name = re.sub(r"[^0-9a-zA-Z]+", "_", tool_id).strip("_").lower() or "tool"
    if name[0].isdigit():
        name = f"t_{name}"
    if keyword.iskeyword(name):
        name = f"{name}_"
    return name


# ── manifest (single source of truth) ───────────────────────────────────────

@dataclass
class ToolBinding:
    func_name: str
    module: str  # python module name, e.g. "text_to_image"
    task_type: str  # original, e.g. "text-to-image"
    tool_id: str
    descriptor: Any = field(repr=False, default=None)


@dataclass
class Manifest:
    # module -> func_name -> ToolBinding
    by_module: dict[str, dict[str, ToolBinding]]

    def iter_bindings(self):
        for funcs in self.by_module.values():
            yield from funcs.values()

    def to_json(self) -> dict[str, Any]:
        return {
            "version": 1,
            "tools": {
                module: {
                    fn: {"tool_id": b.tool_id, "task_type": b.task_type}
                    for fn, b in funcs.items()
                }
                for module, funcs in sorted(self.by_module.items())
            },
        }


def build_manifest(registry) -> Manifest:
    """Enumerate the live registry into a name-stable manifest.

    This is the single source of truth: both the materialized stubs and the
    runtime import namespace are derived from it, so the readable catalog and
    the callable surface are guaranteed identical.
    """
    by_module: dict[str, dict[str, ToolBinding]] = {}
    try:
        all_tools = registry.list_all_tools()
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"tool_fs: failed to enumerate registry: {e}")
        return Manifest(by_module={})

    # Deterministic order so disambiguation suffixes are stable across runs.
    for full_id, _provider, descriptor in sorted(all_tools, key=lambda t: t[0]):
        task_types = list(getattr(descriptor, "task_types", None) or [])
        if not task_types:
            primary = getattr(descriptor, "task_type", None)
            task_types = [primary] if primary else ["misc"]
        for task_type in task_types:
            module = module_for_task(task_type)
            base = _base_pyname(full_id)
            funcs = by_module.setdefault(module, {})
            name = base
            if name in funcs and funcs[name].tool_id != full_id:
                # Disambiguate deterministically with a provider-derived suffix.
                provider_prefix = full_id.split(":", 1)[0] if ":" in full_id else "x"
                suffix = re.sub(r"[^0-9a-z]+", "", provider_prefix.lower()) or "alt"
                name = f"{base}_{suffix}"
                counter = 2
                while name in funcs and funcs[name].tool_id != full_id:
                    name = f"{base}_{suffix}{counter}"
                    counter += 1
            funcs[name] = ToolBinding(
                func_name=name,
                module=module,
                task_type=task_type,
                tool_id=full_id,
                descriptor=descriptor,
            )
    return Manifest(by_module=by_module)


def listed_manifest(registry, workspace_dir: str | Path | None) -> Manifest:
    """The manifest the agent was shown, for binding ``stimma.tools``.

    Function names depend on which providers list a tool at the moment the
    catalog is built (a second provider's copy gets a suffix). Rebuilding them
    from the live registry when code runs can rename or drop a tool the stubs
    list, so a listed name fails to import. Bind from the snapshot written with
    the stubs instead: every listed name keeps its tool. Tools that appeared
    since are added under their live names where those are free.
    """
    live = build_manifest(registry)
    path = Path(workspace_dir) / ".stimma" / ".manifest.json" if workspace_dir else None
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))["tools"] if path and path.is_file() else None
    except Exception as e:
        log.warning(f"tool_fs: unreadable catalog snapshot {path}: {e}")
        snapshot = None
    if not snapshot:
        return live
    descriptors = {b.tool_id: b.descriptor for b in live.iter_bindings()}
    by_module: dict[str, dict[str, ToolBinding]] = {}
    for module, funcs in snapshot.items():
        for fn, entry in funcs.items():
            by_module.setdefault(module, {})[fn] = ToolBinding(
                func_name=fn,
                module=module,
                task_type=entry["task_type"],
                tool_id=entry["tool_id"],
                descriptor=descriptors.get(entry["tool_id"]),
            )
    for b in live.iter_bindings():
        funcs = by_module.setdefault(b.module, {})
        if b.func_name not in funcs and all(x.tool_id != b.tool_id for x in funcs.values()):
            funcs[b.func_name] = b
    return Manifest(by_module=by_module)


# ── JSON Schema -> Python type rendering ────────────────────────────────────

_MEDIA_HINTS = ("input_image", "image", "media", "mask", "audio", "video")


def _py_type_for(prop: dict[str, Any], prop_name: str, *, enum_inline: bool) -> str:
    """Render a JSON-schema property as a Python type annotation string."""
    enum = prop.get("enum")
    if isinstance(enum, list) and enum:
        if enum_inline:
            rendered = ", ".join(repr(v) for v in enum)
            return f"Literal[{rendered}]"
        # large enum: fall back to the base type, value list lives in a file
        # referenced from the docstring.
    jtype = prop.get("type")
    if isinstance(jtype, list):
        jtype = next((t for t in jtype if t != "null"), jtype[0] if jtype else None)
    if jtype == "string":
        return "str"
    if jtype == "integer":
        return "int"
    if jtype == "number":
        return "float"
    if jtype == "boolean":
        return "bool"
    if jtype == "array":
        items = prop.get("items")
        if isinstance(items, dict):
            inner = _py_type_for(items, prop_name, enum_inline=enum_inline)
            return f"list[{inner}]"
        return "list"
    if jtype == "object":
        return "dict"
    # Heuristic for media-bearing params lacking explicit types.
    low = prop_name.lower()
    if any(h in low for h in _MEDIA_HINTS):
        return "int | str"
    return "Any"


def _is_media_param(prop_name: str, prop: dict[str, Any]) -> bool:
    low = prop_name.lower()
    return any(h in low for h in _MEDIA_HINTS)


@dataclass
class _RenderedParam:
    name: str
    annotation: str
    default: str | None  # repr string or None if required
    doc: str | None
    is_auto_default: bool = False


def _collect_controlnet(schema: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for prop in (schema.get("properties") or {}).values():
        if not isinstance(prop, dict):
            continue
        cn = prop.get("x-controlnet")
        if isinstance(cn, list):
            for entry in cn:
                cid = entry.get("id") if isinstance(entry, dict) else entry
                if isinstance(cid, str) and cid not in found:
                    found.append(cid)
    return found


def _native_prompt_format(tool_id: str, task_type: str) -> str | None:
    try:
        from routes.generation import native_prompt_format
        return native_prompt_format(tool_id, task_type)
    except Exception:
        return None


def _can_vary_prompt(tool_id: str, task_type: str) -> bool:
    try:
        from routes.generation import can_vary_prompt
        return can_vary_prompt(tool_id, task_type)
    except Exception:
        return False


def _render_params(
    schema: dict[str, Any],
    tool_id: str,
    *,
    enum_threshold: int,
) -> tuple[list[_RenderedParam], dict[str, list[str]]]:
    """Return rendered params and a map of {enum_file_stem: values} for spills."""
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    params: list[_RenderedParam] = []
    enum_spills: dict[str, list[str]] = {}

    def handle_enums(prop: dict[str, Any], path: str) -> str | None:
        """Spill an over-threshold enum to a file; return its stem, else None."""
        enum = prop.get("enum")
        if not (isinstance(enum, list) and enum):
            return None
        if len(enum) <= enum_threshold:
            return None
        stem = re.sub(r"[^0-9a-zA-Z]+", "_", f"{_base_pyname(tool_id)}_{path}").strip("_")
        enum_spills[stem] = [str(v) for v in enum]
        return stem

    # Order: required first (no defaults), then optional, auto-defaults last.
    items = list(props.items())

    def sort_key(item):
        name, prop = item
        is_req = name in required
        is_auto = name in _AUTO_DEFAULT_PARAMS
        return (0 if is_req else (2 if is_auto else 1), name)

    for name, prop in sorted(items, key=sort_key):
        if not isinstance(prop, dict):
            prop = {}
        own_stem = handle_enums(prop, name)
        inline = own_stem is None

        # Walk one level into array items. Nested enums (e.g. loras[].path) can
        # never reach the annotation — an array of objects renders as list[dict],
        # which has nowhere to carry them — so they are documented instead. Every
        # nested enum gets surfaced: spilled ones as a file pointer, small ones
        # inline. A nested enum that is neither is invisible to the caller, who
        # then has no way to discover the tool's valid values at all.
        nested_notes: list[str] = []
        items_schema = prop.get("items")
        if isinstance(items_schema, dict):
            item_required = set(items_schema.get("required") or [])
            # Structured items (list[dict]) can't carry their fields in the
            # annotation, so every field is documented; plain item enums keep
            # the short form.
            document_all = prop.get("x-control") not in (None, "lora_picker") or item_required
            for sub_name, sub_prop in (items_schema.get("properties") or {}).items():
                if not isinstance(sub_prop, dict):
                    continue
                sub_enum = sub_prop.get("enum")
                if isinstance(sub_enum, list) and sub_enum:
                    sub_stem = handle_enums(sub_prop, f"{name}.{sub_name}")
                    if sub_stem:
                        note = f"see .stimma/enums/{sub_stem}.txt (grep it)"
                    else:
                        note = "one of " + ", ".join(repr(str(v)) for v in sub_enum)
                    nested_notes.append(f"{name}[].{sub_name}: {note}")
                    continue
                if not document_all:
                    continue
                parts = [_py_type_for(sub_prop, sub_name, enum_inline=True)]
                if sub_name in item_required:
                    parts.append("required")
                if sub_prop.get("x-media") is not None:
                    parts.append("library media id or workspace path")
                desc = " ".join(str(sub_prop.get("description") or "").split())
                nested_notes.append(
                    f"{name}[].{sub_name} ({', '.join(parts)})" + (f": {desc}" if desc else ""))

        annotation = _py_type_for(prop, name, enum_inline=inline)
        is_required = name in required
        is_auto = name in _AUTO_DEFAULT_PARAMS

        default_repr: str | None
        if is_required:
            default_repr = None
        elif "default" in prop:
            default_repr = repr(prop["default"])
        elif annotation.startswith("list"):
            default_repr = "[]"
        elif annotation.startswith("dict"):
            default_repr = "{}"
        else:
            default_repr = "None"
            if "| None" not in annotation and not annotation.startswith("Literal"):
                annotation = f"{annotation} | None"

        doc = prop.get("description")
        if isinstance(doc, str):
            doc = " ".join(doc.split())
        else:
            doc = None
        if not inline and own_stem:
            ref = f"see .stimma/enums/{own_stem}.txt (grep it)"
            doc = f"{doc.rstrip('.') + '. ' if doc else ''}{ref}"
        if prop.get("x-search-options") is True and inline:
            ref = (
                f'to see the choices, print(await stimma.search_options("{tool_id}", "{name}", "<words>")) '
                "in run_code and pass a result's value. The default is only the first choice, not a "
                "recommendation: pick one that fits"
            )
            doc = f"{doc.rstrip('.') + '. ' if doc else ''}{ref}"
        if nested_notes:
            doc = f"{doc.rstrip('.') + '. ' if doc else ''}" + "; ".join(nested_notes)

        params.append(
            _RenderedParam(
                name=name,
                annotation=annotation,
                default=default_repr,
                doc=doc,
                is_auto_default=is_auto,
            )
        )

    return params, enum_spills


def render_tool_stub(
    binding: ToolBinding,
    *,
    enum_threshold: int = ENUM_INLINE_THRESHOLD,
    lora_notes_file: str | None = None,
) -> tuple[str, dict[str, list[str]]]:
    """Render a body-less typed stub for one tool. Returns (text, enum_spills)."""
    descriptor = binding.descriptor
    schema = getattr(descriptor, "parameter_schema", None) or {}
    name = getattr(descriptor, "name", None) or binding.tool_id
    description = (
        getattr(descriptor, "description", None)
        or getattr(descriptor, "subtitle", None)
        or ""
    )
    description = " ".join(str(description).split())

    params, enum_spills = _render_params(schema, binding.tool_id, enum_threshold=enum_threshold)
    controlnet_ids = _collect_controlnet(schema)
    # Generative tools (those that take a prompt) can seed a call from a prior
    # result's recorded parameters. Synthesized like `controlnet` — not in the
    # provider schema, resolved at dispatch.
    supports_params_from = "prompt" in (schema.get("properties") or {})
    supports_vary = supports_params_from and _can_vary_prompt(binding.tool_id, binding.task_type)
    # Data tools (detect-objects, ...) return a plain dict of results, not media.
    metadata = getattr(descriptor, "metadata", None) or {}
    metadata_only = bool(metadata.get("metadata_only"))
    # Provider-authored guidance for calling the tool (STP metadata.instructions),
    # e.g. which input_images slot is the first frame and which the last.
    instructions = metadata.get("instructions")
    instructions = (
        " ".join(instructions.split()).replace("\\", "\\\\").replace('"""', '\\"""')
        if isinstance(instructions, str) else ""
    )
    output_keys = list(((getattr(descriptor, "output_schema", None) or {}).get("properties") or {}).keys())

    lines: list[str] = []
    lines.append('"""AUTO-GENERATED — read-only. Regenerated when providers change."""')
    lines.append("from __future__ import annotations")
    lines.append("from typing import Any, Literal")
    lines.append("")
    lines.append("# Annotations are illustrative; pass keyword arguments.")
    lines.append("#   media params accept a library media id (int) or a workspace path (str)")
    if metadata_only:
        keys_note = f" ({', '.join(output_keys)})" if output_keys else ""
        lines.append(f"#   returns a plain dict of results{keys_note} — no media is generated")
    else:
        lines.append("#   the returned ToolResult has: .media_id .path .seed .width .height"
                     + (" .sent_prompt" if supports_params_from else "")
                     + (" .choices .draw_seed" if supports_vary else ""))
    lines.append("")

    # Signature
    lines.append(f"async def {binding.func_name}(")
    lines.append("    *,")
    for p in params:
        if p.default is None:
            lines.append(f"    {p.name}: {p.annotation},")
        else:
            lines.append(f"    {p.name}: {p.annotation} = {p.default},")
    if controlnet_ids:
        cn_lit = ", ".join(repr(c) for c in controlnet_ids)
        lines.append(f"    controlnet: Literal[{cn_lit}] | None = None,")
    if supports_params_from:
        lines.append("    params_from: int | None = None,")
        lines.append("    enhance_prompt: bool | None = None,")
    if supports_vary:
        lines.append("    vary: bool = False,")
        lines.append("    keep_choices: dict | None = None,")
        lines.append("    draw_seed: int | None = None,")
    lines.append(") -> dict:" if metadata_only else ") -> ToolResult:")

    # Docstring
    doc: list[str] = []
    provider_label = _provider_label(binding.tool_id)
    if provider_label:
        title = f"{name} — {binding.task_type} · {provider_label}."
    else:
        title = f"{name} — {binding.task_type}."
    doc.append(title)
    if description:
        doc.append("")
        doc.append(description)
    if instructions:
        doc.append("")
        doc.append(f"Usage: {instructions}")
    doc.append("")
    doc.append(f'tool_id: "{binding.tool_id}"  ·  task_type: "{binding.task_type}"')
    doc.append("")
    doc.append("Call from run_code / run_file:")
    doc.append(f"    from stimma.tools.{binding.module} import {binding.func_name}")
    doc.append(f"    r = await {binding.func_name}(...)")
    doc.append("In a flow program.py:")
    doc.append(f'    tool("{binding.tool_id}", task_type="{binding.task_type}", ...)')

    if metadata_only:
        doc.append("")
        keys_note = f" with keys: {', '.join(output_keys)}" if output_keys else ""
        doc.append(f"Returns a plain dict{keys_note}. No media is generated.")

    documented = [p for p in params if p.doc and not p.is_auto_default]
    if documented:
        doc.append("")
        doc.append("Parameters:")
        for p in documented:
            doc.append(f"    {p.name}: {p.doc}")
    auto = [p for p in params if p.is_auto_default]
    if auto:
        doc.append("")
        doc.append(
            "Auto-tuned (only pass to override): "
            + ", ".join(p.name for p in auto)
            + "."
        )
    if controlnet_ids:
        doc.append("")
        doc.append("controlnet preprocessors:")
        for cid in controlnet_ids:
            doc.append(f"    {cid}: {_CONTROLNET_DESCRIPTIONS.get(cid, cid)}")
    if supports_params_from:
        doc.append("")
        doc.append("Reuse a prior result's settings:")
        doc.append(
            "    params_from: a library media id. Start from that image's recorded "
            "generation parameters (its settings, not its pixels) and override only what you pass."
        )
        doc.append(
            "    Pass the ACTUAL media id of the result you're building on (it appears in "
            "that result's generation summary). With a fresh seed you get the same concept, "
            "new roll; KEEPING its seed and changing one prompt detail gives a near-miss "
            "('same but ...') where identity holds and only the detail shifts."
        )

    if supports_params_from:
        prompt_format = _native_prompt_format(binding.tool_id, binding.task_type)
        doc.append("")
        if prompt_format:
            from prompt_formats import prompt_format_guidance
            doc.append(
                "Prompt format: " + prompt_format_guidance(prompt_format)
            )
        else:
            doc.append(
                "enhance_prompt: omit to send your prompt exactly as written; True rewrites it into "
                "this model's preferred style first."
            )
    if supports_vary:
        from .prompt_handling import DRAW_SEED_DOC, KEEP_CHOICES_DOC, VARY_DOC
        doc.append("")
        doc.append(f"    vary: {VARY_DOC}")
        doc.append(f"    keep_choices: {KEEP_CHOICES_DOC}")
        doc.append(f"    draw_seed: {DRAW_SEED_DOC}")

    if lora_notes_file:
        doc.append("")
        doc.append(f"The user wrote trigger words and notes for some of these LoRAs: {lora_notes_file}")

    lines.append('    """')
    for d in doc:
        lines.append(f"    {d}" if d else "")
    lines.append('    """')
    lines.append("    ...")
    lines.append("")

    return "\n".join(lines), enum_spills


# ── materialization ─────────────────────────────────────────────────────────

_README = """\
# .stimma/ — your tool catalog as a filesystem (read-only, auto-generated)

This tree IS the documentation AND the exact shape of what you can call. It is
regenerated from the live provider registry; do not edit it (writes are
rejected).

## Find a tool
    ls .stimma/tools/                      # task categories
    ls .stimma/tools/text-to-image/        # tools in a category
    grep -ril upscale .stimma/tools/       # search by capability
    cat .stimma/tools/text-to-image/<tool>.py   # exact signature + docs

Each file is a body-less, typed function. Its signature is the parameter
contract; its docstring carries the tool_id, task_type, and notes. The function
name and its `from stimma.tools.<category> import <name>` path are real — they
resolve to the live tool with that exact signature.

## Call a tool (run_code / run_file — this is how you act)
Import it by the REAL function name you read from this directory (the `.py`
filename / the `def` in the stub):

    from stimma.tools.text_to_image import <tool>   # <tool> = a real name from .stimma/tools/text-to-image/
    r = await <tool>(prompt="a cat", width=1024)
    stimma.show(r, role="final")

`r` is a ToolResult: `.media_id`, `.path`, `.seed`, `.width`, `.height`,
`.open()` -> PIL.Image. Submit all independent generations together with
`asyncio.gather(...)`; the runtime and provider manage concurrency.
When each call builds on the last, `with stimma.batch(title, total=n):`
around the loop tells the chat how many are coming.
Category directory names use hyphens; the import module uses
underscores (`text-to-image` -> `text_to_image`).

## Large option lists
A parameter with thousands of valid values (e.g. loras) is not inlined in the
signature. Its docstring points to `.stimma/enums/<name>.txt`, one value per
line — grep it.

Some lists (e.g. voices) are searched live instead. The docstring gives the
`stimma.search_options(...)` call; each result has the value to pass, a label
and a description.

## LoRA notes
`.stimma/lora-notes/` holds the user's trigger words and notes for their LoRAs,
one file per tool, when they have written any. A tool's docstring points to its
file. Read it before using those LoRAs: most need their trigger word in the prompt.

## In a flow (program.py)
Use the same catalog to find the `tool_id` and `task_type`, then write
`tool("<tool_id>", task_type="<task_type>", ...)`.
"""


_HELP_README = """
## The stimma SDK
`.stimma/help/` is the manual for everything else `stimma` does in run_code, one
file per topic (library, draw, contact-sheets, packages, image, similarity ...),
plus guides: `long-work.md` for loops and open-ended runs, `writing-skills.md`.
"""


def _render_lora_notes(notes: list[dict]) -> str:
    lines = ["# LoRA notes", "", "The user's trigger words and notes for these LoRAs.", ""]
    for note in notes:
        lines.append(f"## {note['value']}")
        if note.get("trigger_words"):
            lines.append(f"Trigger words: {', '.join(note['trigger_words'])}")
        if note.get("notes"):
            lines.append(f"Notes: {note['notes']}")
        lines.append("")
    return "\n".join(lines)


def _write_if_changed(path: Path, content: str) -> bool:
    try:
        if path.exists() and path.read_text(encoding="utf-8") == content:
            return False
    except Exception:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


async def materialize_tool_fs_with_lora_notes(registry, workspace_dir: str | Path, *, sdk_help: bool = True) -> Path:
    """Materialize the catalog with the current profile's LoRA notes.

    ``sdk_help=False`` leaves out the SDK's manual, which describes run_code and not flows."""
    from lora_notes import LORAS_PARAMETER, agent_notes_by_tool

    manifest = build_manifest(registry)
    tool_ids = sorted({
        b.tool_id
        for b in manifest.iter_bindings()
        if LORAS_PARAMETER in ((getattr(b.descriptor, "parameter_schema", None) or {}).get("properties") or {})
    })
    notes = await agent_notes_by_tool(None, tool_ids)
    return materialize_tool_fs(registry, workspace_dir, manifest=manifest, lora_notes=notes, sdk_help=sdk_help)


def materialize_tool_fs(
    registry,
    workspace_dir: str | Path,
    *,
    enum_threshold: int = ENUM_INLINE_THRESHOLD,
    manifest: Manifest | None = None,
    lora_notes: dict[str, list[dict]] | None = None,
    sdk_help: bool = True,
) -> Path:
    """Write the ``.stimma/`` readable catalog into ``workspace_dir``.

    Idempotent: unchanged files are not rewritten, and the whole tree is
    fingerprinted so an unchanged catalog is a cheap no-op (safe to call every
    turn). Returns the ``.stimma`` root path.
    """
    workspace_dir = Path(workspace_dir)
    root = workspace_dir / ".stimma"
    manifest = manifest or build_manifest(registry)

    from prompt_formats import render_h3_prompt_reference
    references = {}
    if any(
        _native_prompt_format(b.tool_id, b.task_type) == "MiniMax H3"
        for b in manifest.iter_bindings()
    ):
        references["minimax-h3.md"] = render_h3_prompt_reference()

    help_pages: dict[str, str] = {}
    if sdk_help:
        from .sdk_help import help_pages as render_help_pages
        help_pages = render_help_pages()

    # Fingerprint the catalog so we can skip the whole walk when nothing changed.
    fp_src = json.dumps(
        {
            "renderer": _RENDERER_VERSION,
            "threshold": enum_threshold,
            "prompt_format_references": references,
            "help": help_pages,
            "lora_notes": lora_notes or {},
            "tools": {
                module: {fn: b.tool_id for fn, b in funcs.items()}
                for module, funcs in manifest.by_module.items()
            },
        },
        sort_keys=True,
    )
    # Include schema hashes so a provider editing a tool's params refreshes too.
    schema_fp = hashlib.sha256()
    for b in sorted(manifest.iter_bindings(), key=lambda b: (b.module, b.func_name)):
        schema = getattr(b.descriptor, "parameter_schema", None) or {}
        schema_fp.update(b.tool_id.encode())
        schema_fp.update(json.dumps(schema, sort_keys=True, default=str).encode())
        schema_fp.update(str(_native_prompt_format(b.tool_id, b.task_type)).encode())
    fingerprint = hashlib.sha256((fp_src + schema_fp.hexdigest()).encode()).hexdigest()

    fp_path = root / ".fingerprint"
    try:
        if fp_path.exists() and fp_path.read_text(encoding="utf-8").strip() == fingerprint:
            return root
    except Exception:
        pass

    # (Re)generate. Build the desired file set, then prune stale files.
    desired: dict[Path, str] = {}
    desired[root / "README.md"] = _README + (_HELP_README if help_pages else "")
    for filename, content in references.items():
        desired[root / "prompt-formats" / filename] = content
    for filename, content in help_pages.items():
        desired[root / "help" / filename] = content

    enum_files: dict[str, list[str]] = {}
    for module, funcs in manifest.by_module.items():
        task_dir = root / "tools" / next(
            (b.task_type for b in funcs.values()), module
        )
        for fn, binding in funcs.items():
            notes_file = None
            tool_notes = (lora_notes or {}).get(binding.tool_id)
            if tool_notes:
                notes_file = f".stimma/lora-notes/{module}.{fn}.md"
                desired[root / "lora-notes" / f"{module}.{fn}.md"] = _render_lora_notes(tool_notes)
            text, spills = render_tool_stub(binding, enum_threshold=enum_threshold, lora_notes_file=notes_file)
            desired[task_dir / f"{fn}.py"] = text
            for stem, values in spills.items():
                enum_files[stem] = values

    for stem, values in enum_files.items():
        desired[root / "enums" / f"{stem}.txt"] = "\n".join(values) + "\n"

    desired[root / ".manifest.json"] = json.dumps(manifest.to_json(), indent=2)

    # Prune files under managed subtrees that are no longer desired.
    managed = [root / "tools", root / "enums", root / "prompt-formats", root / "lora-notes",
               root / "help"]
    existing: set[Path] = set()
    for base in managed:
        if base.exists():
            existing.update(p for p in base.rglob("*") if p.is_file())
    for stale in existing - set(desired):
        try:
            stale.unlink()
        except Exception:
            pass

    for path, content in desired.items():
        _write_if_changed(path, content)

    # Drop now-empty task directories.
    for base in managed:
        if base.exists():
            for d in sorted(base.rglob("*"), reverse=True):
                if d.is_dir() and not any(d.iterdir()):
                    try:
                        d.rmdir()
                    except Exception:
                        pass

    _write_if_changed(fp_path, fingerprint)
    return root


# ── runtime binding ─────────────────────────────────────────────────────────

def build_tools_namespace(sdk, manifest: Manifest) -> dict[str, ModuleType]:
    """Build ``stimma.tools.<task>`` modules bound to a live ``sdk``.

    Returns an ``extra_modules`` map for the sandbox import hook so that
    ``from stimma.tools.text_to_image import flux_klein_9b`` resolves to an async
    function that dispatches ``sdk._dispatch_tool(tool_id, _task_type=..., **kwargs)``.
    Computed from the same manifest the stubs are rendered from, so the imported
    callable and the ``cat``-able stub are the same tool.
    """
    extra: dict[str, ModuleType] = {}
    tools_pkg = ModuleType("stimma.tools")

    for module, funcs in manifest.by_module.items():
        mod = ModuleType(f"stimma.tools.{module}")
        for fn, binding in funcs.items():
            setattr(mod, fn, _make_bound_tool(sdk, binding))
        # Self-correcting failure: importing a name that isn't a real tool
        # (e.g. a placeholder like `gen`) raises an error listing the actual
        # tool function names in this category, so the model retries correctly
        # instead of guessing the same fake name again.
        task = next((b.task_type for b in funcs.values()), module)
        mod.__getattr__ = _make_missing_tool_attr(module, task, sorted(funcs))
        extra[f"stimma.tools.{module}"] = mod
        setattr(tools_pkg, module, mod)

    tools_pkg.__getattr__ = _make_missing_category_attr(sorted(manifest.by_module))
    extra["stimma.tools"] = tools_pkg
    return extra


def _make_missing_tool_attr(module: str, task_type: str, available: list[str]):
    def __getattr__(name: str):
        if name.startswith("_"):  # let import machinery probe dunders normally
            raise AttributeError(name)
        shown = ", ".join(available[:40])
        more = "" if len(available) <= 40 else f" (+{len(available) - 40} more)"
        raise ImportError(
            f"'{name}' is not a tool in stimma.tools.{module}. Tool functions are "
            f"named after the actual tool, not a generic placeholder — read "
            f".stimma/tools/{task_type}/ and import an exact name. "
            f"Available in this category: {shown}{more}"
        )

    return __getattr__


def _make_missing_category_attr(modules: list[str]):
    def __getattr__(name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise ImportError(
            f"'{name}' is not a task category. Categories (import as "
            f"stimma.tools.<category>): {', '.join(modules)}. Browse .stimma/tools/."
        )

    return __getattr__


def _make_bound_tool(sdk, binding: ToolBinding):
    async def _bound(**kwargs):
        return await sdk._dispatch_tool(
            binding.tool_id, _task_type=binding.task_type, **kwargs
        )

    _bound.__name__ = binding.func_name
    _bound.__qualname__ = f"stimma.tools.{binding.module}.{binding.func_name}"
    _bound.__doc__ = f'{binding.tool_id} ({binding.task_type})'
    _bound.tool_id = binding.tool_id
    return _bound


def tool_import_names(manifest: Manifest) -> dict[str, set[str]]:
    """Map module -> {func names}, for the linter to validate tool imports."""
    return {m: set(funcs) for m, funcs in manifest.by_module.items()}
