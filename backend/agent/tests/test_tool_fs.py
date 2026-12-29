"""Unit tests for the .stimma/ filesystem tool-surface generator."""

from __future__ import annotations

import ast
import pytest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.v2 import tool_fs


@dataclass
class FakeDescriptor:
    name: str
    description: str
    task_types: list[str]
    parameter_schema: dict[str, Any]
    subtitle: str = ""
    task_type: str | None = None


@dataclass
class FakeRegistry:
    tools: list[tuple[str, Any, FakeDescriptor]]

    def list_all_tools(self):
        return list(self.tools)


def _t2i_schema(extra_loras: int = 0):
    schema = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "The text prompt."},
            "width": {"type": "integer", "default": 1024},
            "height": {"type": "integer", "default": 1024},
            "seed": {"type": "integer"},
            "sampler": {
                "type": "string",
                "default": "euler",
                "enum": ["euler", "euler_a", "dpmpp_2m", "ddim"],
            },
            "steps": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50},
        },
        "required": ["prompt"],
    }
    if extra_loras:
        schema["properties"]["loras"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "enum": [f"lora_{i}" for i in range(extra_loras)]},
                    "weight": {"type": "number", "default": 1.0},
                },
            },
        }
    return schema


def _small_lora_schema():
    """A LoRA catalog too small to spill — the shape that used to vanish."""
    schema = _t2i_schema()
    schema["properties"]["loras"] = {
        "type": "array",
        "description": "LoRAs to apply",
        "items": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "enum": [
                        "styles/alpha.safetensors",
                        "styles/beta.safetensors",
                        "styles/gamma.safetensors",
                    ],
                },
                "blend": {"type": "string", "enum": ["add", "concat"]},
                "weight": {"type": "number", "default": 1.0},
            },
        },
    }
    return schema


def _registry():
    return FakeRegistry(
        tools=[
            (
                "comfyui:flux-klein-9b",
                None,
                FakeDescriptor(
                    name="Flux (Klein 9B)",
                    description="Fast text to image.",
                    task_types=["text-to-image"],
                    parameter_schema=_t2i_schema(),
                ),
            ),
            (
                "comfyui:big-lora-model",
                None,
                FakeDescriptor(
                    name="Big Lora Model",
                    description="Model with a huge lora catalog.",
                    task_types=["text-to-image", "image-to-image"],
                    parameter_schema=_t2i_schema(extra_loras=5000),
                ),
            ),
            (
                "comfyui:small-lora-model",
                None,
                FakeDescriptor(
                    name="Small Lora Model",
                    description="Model with a handful of loras.",
                    task_types=["text-to-image"],
                    parameter_schema=_small_lora_schema(),
                ),
            ),
            (
                "replicate:flux-klein-9b",  # name collision with comfyui in same task
                None,
                FakeDescriptor(
                    name="Flux Klein (Replicate)",
                    description="Same local name, different provider.",
                    task_types=["text-to-image"],
                    parameter_schema=_t2i_schema(),
                ),
            ),
        ]
    )


def test_manifest_modules_and_collision():
    m = tool_fs.build_manifest(_registry())
    assert "text_to_image" in m.by_module
    assert "image_to_image" in m.by_module  # from the multi-task tool

    t2i = m.by_module["text_to_image"]
    # comfyui:flux-klein-9b -> flux_klein_9b
    assert "flux_klein_9b" in t2i
    assert t2i["flux_klein_9b"].tool_id == "comfyui:flux-klein-9b"
    # collision disambiguated, never silently dropped
    assert any(b.tool_id == "replicate:flux-klein-9b" for b in t2i.values())
    assert len({b.tool_id for b in t2i.values()}) == len(t2i)


def test_stub_is_valid_python_and_typed():
    m = tool_fs.build_manifest(_registry())
    binding = m.by_module["text_to_image"]["flux_klein_9b"]
    text, spills = tool_fs.render_tool_stub(binding)
    # Must parse as Python (it's body-less docs but must be syntactically real).
    tree = ast.parse(text)
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef))
    assert fn.name == "flux_klein_9b"
    # required param has no default; keyword-only
    kwonly = {a.arg for a in fn.args.kwonlyargs}
    assert "prompt" in kwonly
    # small enum inlined as Literal
    assert "Literal['euler'" in text
    # tool_id + task_type discoverable in the docstring for flow authors
    assert '"comfyui:flux-klein-9b"' in text
    assert '"text-to-image"' in text
    # provider locality is surfaced in the title line so a grep over the
    # catalog can tell a local ComfyUI tool from its cloud namesake at a glance
    assert "ComfyUI (local)" in text
    assert not spills  # no large enums here


def test_generative_stub_gets_params_from_kwarg():
    """A prompt-bearing (generative) tool exposes `params_from` so the agent can
    seed a call from a prior result's recorded parameters instead of re-typing
    them; the kwarg is optional and keyword-only."""
    m = tool_fs.build_manifest(_registry())
    binding = m.by_module["text_to_image"]["flux_klein_9b"]
    text, _ = tool_fs.render_tool_stub(binding)
    assert "params_from: int | None = None" in text
    tree = ast.parse(text)
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef))
    assert "params_from" in {a.arg for a in fn.args.kwonlyargs}
    # The docstring draws the settings-vs-pixels line so it can't be mistaken for
    # an image/reference input.
    assert "not its pixels" in text


def test_non_generative_stub_has_no_params_from():
    """A transform tool with no prompt (e.g. upscale) has no generation flow to
    reuse, so `params_from` is not synthesized onto it."""
    binding = tool_fs.ToolBinding(
        func_name="upscale",
        module="upscale",
        task_type="upscale",
        tool_id="comfyui:upscale",
        descriptor=FakeDescriptor(
            name="Upscale",
            description="2x upscaler.",
            task_types=["upscale"],
            parameter_schema={
                "type": "object",
                "properties": {
                    "input_image": {"type": "string"},
                    "scale": {"type": "integer", "default": 2},
                },
                "required": ["input_image"],
            },
        ),
    )
    text, _ = tool_fs.render_tool_stub(binding)
    assert "params_from" not in text


def test_metadata_only_stub_documents_dict_return():
    """A metadata-only data tool (detect-objects) must not promise a ToolResult —
    it returns a plain dict, and the stub says so with the output keys."""

    @dataclass
    class MetaDescriptor(FakeDescriptor):
        metadata: dict = field(default_factory=lambda: {"metadata_only": True})
        output_schema: dict = field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "detections": {"type": "array"},
                "count": {"type": "integer"},
                "image_size": {"type": "object"},
            },
        })

    binding = tool_fs.ToolBinding(
        func_name="detect_objects",
        module="detect_objects",
        task_type="detect-objects",
        tool_id="builtin:detect-objects",
        descriptor=MetaDescriptor(
            name="Detect Objects",
            description="Find objects.",
            task_types=["detect-objects"],
            parameter_schema={
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "What to find."},
                    "input_images": {"type": "array"},
                },
                "required": ["subject", "input_images"],
            },
        ),
    )
    text, _ = tool_fs.render_tool_stub(binding)
    ast.parse(text)
    assert ") -> dict:" in text
    assert "ToolResult" not in text
    assert "detections" in text and "image_size" in text


def test_large_enum_spills_to_file_not_signature():
    m = tool_fs.build_manifest(_registry())
    binding = m.by_module["text_to_image"]["big_lora_model"]
    text, spills = tool_fs.render_tool_stub(binding, enum_threshold=100)
    # 5000-entry enum must NOT be inlined
    assert "lora_4999" not in text
    assert spills, "expected an enum spill file"
    stem, values = next(iter(spills.items()))
    assert len(values) == 5000
    # The docstring's grep hint must point at the file that actually gets written.
    assert f".stimma/enums/{stem}.txt" in text


def test_small_nested_enum_is_inlined_in_docstring():
    """
    A nested enum below the spill threshold has nowhere to go: an array of
    objects renders as `list[dict]`, so the annotation cannot carry it, and it
    is too small to spill to a file. It must appear in the docstring, or the
    caller has no way to discover the tool's valid values at all.
    """
    m = tool_fs.build_manifest(_registry())
    binding = m.by_module["text_to_image"]["small_lora_model"]
    text, spills = tool_fs.render_tool_stub(binding, enum_threshold=100)

    assert not spills, "3 options should not spill to a file"
    assert "loras[].path: one of" in text
    for path in ("styles/alpha.safetensors", "styles/beta.safetensors"):
        assert repr(path) in text, f"{path} must be discoverable in the stub"
    ast.parse(text)


def test_every_nested_enum_is_surfaced_not_just_the_first():
    """Two nested enums on one param must both be documented."""
    m = tool_fs.build_manifest(_registry())
    binding = m.by_module["text_to_image"]["small_lora_model"]
    text, _ = tool_fs.render_tool_stub(binding, enum_threshold=100)
    assert "loras[].path:" in text
    assert "loras[].blend:" in text


def test_materialize_writes_tree_and_is_idempotent(tmp_path: Path):
    reg = _registry()
    root = tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100)
    assert (root / "README.md").exists()
    assert (root / "tools" / "text-to-image" / "flux_klein_9b.py").exists()
    assert (root / "tools" / "image-to-image").exists()
    assert (root / ".manifest.json").exists()
    enums = list((root / "enums").glob("*.txt"))
    assert enums, "large lora enum should have spilled to a file"

    # Second call with unchanged catalog must be a cheap no-op (fingerprint hit).
    fp1 = (root / ".fingerprint").read_text()
    tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100)
    fp2 = (root / ".fingerprint").read_text()
    assert fp1 == fp2


def test_materialize_prunes_removed_tools(tmp_path: Path):
    reg = _registry()
    tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100)
    t2i = tmp_path / ".stimma" / "tools" / "text-to-image"
    # The colliding replicate tool got a disambiguated stub name.
    disambiguated = next(p for p in t2i.glob("flux_klein_9b_*.py"))
    assert disambiguated.exists()
    # Remove the replicate tool and regenerate — its stale stub should be pruned,
    # while the un-collided comfyui stub remains.
    reg.tools = [t for t in reg.tools if t[0] != "replicate:flux-klein-9b"]
    tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100)
    assert not disambiguated.exists()
    assert (t2i / "flux_klein_9b.py").exists()


def test_only_tools_that_can_vary_document_it(tmp_path):
    from agent.v2.prompt_handling import VARY_DOC

    speech = "Direct the delivery with short tags in square brackets, such as [whispering]."
    reg = FakeRegistry(tools=[
        ("cloud:krea-2", None, FakeDescriptor(
            name="Krea 2", description="Images.", task_types=["text-to-image"], parameter_schema=_t2i_schema())),
        ("cloud:eleven-v4", None, FakeDescriptor(
            name="Eleven v4", description=speech, task_types=["text-to-speech"],
            parameter_schema={"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]})),
    ])
    root = tool_fs.materialize_tool_fs(reg, tmp_path)
    image = next((root / "tools" / "text-to-image").glob("*.py")).read_text()
    voice = next((root / "tools" / "text-to-speech").glob("*.py")).read_text()
    # One line each, plain words, no feature name.
    assert "vary: bool = False" in image and "keep_choices: dict | None = None" in image
    assert "draw_seed: int | None = None" in image and f"vary: {VARY_DOC}" in image
    assert "fluent" not in image.lower()
    # A speech model's own brackets are the only ones its page mentions.
    assert speech in voice and "exactly as written" in voice
    for gone in ("vary", "keep_choices", "draw_seed", ".choices", "[exact", "{a|b"):
        assert gone not in voice, gone


def test_h3_reference_tracks_enhancer_source_and_is_pruned(tmp_path, monkeypatch):
    import prompts

    reg = FakeRegistry(tools=[(
        "comfyui:minimax-h3-t2v", None,
        FakeDescriptor(
            name="MiniMax H3", description="Video generation.",
            task_types=["text-to-video"], parameter_schema=_t2i_schema(),
        ),
    )])
    monkeypatch.setattr(tool_fs, "_native_prompt_format", lambda *_: "MiniMax H3")
    root = tool_fs.materialize_tool_fs(reg, tmp_path)
    reference = root / "prompt-formats" / "minimax-h3.md"
    text = reference.read_text()
    stub = (root / "tools" / "text-to-video" / "minimax_h3_t2v.py").read_text()
    ast.parse(stub)
    assert ".stimma/prompt-formats/minimax-h3.md" in stub
    assert "requires its documented prompt format" in stub
    assert "enhance_prompt: bool | None = None" in stub
    assert "vary" not in stub  # its format can't be drawn from
    assert "{h3_" not in text and "{protected_text_guidance}" not in text
    for task in ("T2VA", "I2VA", "FL2VA", "L2VA", "REF2VA"):
        assert task in text
    assert "Do not timestamp [Shot 1]" in text
    assert "non_diegetic_music:" in text

    # A prompt edit must refresh an existing chat's catalog, even if the tools
    # and schemas did not change.
    original = prompts.get_prompt
    monkeypatch.setattr(prompts, "get_prompt", lambda *args: original(*args) + "\nUpdated format rule.")
    tool_fs.materialize_tool_fs(reg, tmp_path)
    assert "Updated format rule." in reference.read_text()

    reg.tools.clear()
    tool_fs.materialize_tool_fs(reg, tmp_path)
    assert not reference.exists()


@pytest.mark.asyncio
async def test_runtime_namespace_binds_to_sdk():
    m = tool_fs.build_manifest(_registry())

    calls: list[tuple] = []

    class FakeSDK:
        async def _dispatch_tool(self, tool_id, _task_type=None, **kwargs):
            calls.append((tool_id, _task_type, kwargs))
            return {"ok": True}

    extra = tool_fs.build_tools_namespace(FakeSDK(), m)
    assert "stimma.tools.text_to_image" in extra
    mod = extra["stimma.tools.text_to_image"]
    fn = getattr(mod, "flux_klein_9b")

    await fn(prompt="a cat", width=512)
    assert calls == [("comfyui:flux-klein-9b", "text-to-image", {"prompt": "a cat", "width": 512})]

    # The multi-task tool dispatches with the task_type of the namespace used.
    i2i = extra["stimma.tools.image_to_image"]
    calls.clear()
    await getattr(i2i, "big_lora_model")(prompt="x")
    assert calls[0][1] == "image-to-image"


def test_import_statement_resolves_through_custom_import():
    """Mirror the sandbox: a `from stimma.tools.x import y` statement must resolve
    via a custom __import__ that returns our synthesized modules."""
    m = tool_fs.build_manifest(_registry())

    class FakeSDK:
        async def _dispatch_tool(self, tool_id, _task_type=None, **kwargs):
            return {"tool_id": tool_id}

    extra = tool_fs.build_tools_namespace(FakeSDK(), m)

    def _safe_import(name, g=None, l=None, fromlist=(), level=0):
        if name in extra:
            return extra[name]
        raise ImportError(f"not allowed: {name}")

    g: dict = {"__builtins__": {"__import__": _safe_import}}
    exec("from stimma.tools.text_to_image import flux_klein_9b", g)
    assert "flux_klein_9b" in g and callable(g["flux_klein_9b"])
    # And the package form: `from stimma.tools import text_to_image`
    g2: dict = {"__builtins__": {"__import__": _safe_import}}
    exec("from stimma.tools import text_to_image", g2)
    assert hasattr(g2["text_to_image"], "flux_klein_9b")


def test_importing_unknown_tool_lists_real_names():
    """A placeholder import (e.g. `gen`) must fail with the real tool names,
    so the model self-corrects instead of guessing the same fake name."""
    m = tool_fs.build_manifest(_registry())

    class FakeSDK:
        async def _dispatch_tool(self, *a, **k):
            return {}

    extra = tool_fs.build_tools_namespace(FakeSDK(), m)
    mod = extra["stimma.tools.text_to_image"]
    with pytest.raises(ImportError) as exc:
        getattr(mod, "gen")
    msg = str(exc.value)
    assert "not a tool" in msg
    # lists actual catalog names
    assert "flux_klein_9b" in msg
    # dunders still raise AttributeError so import machinery isn't broken
    with pytest.raises(AttributeError):
        getattr(mod, "__path__")


def test_provider_instructions_render_as_usage():
    """STP metadata.instructions is how a provider tells the agent how to call
    the tool (e.g. input_images=[first_frame, last_frame]); it must survive into
    the stub, and quoting in it must not break the stub's docstring."""

    @dataclass
    class InstructedDescriptor(FakeDescriptor):
        metadata: dict = field(default_factory=lambda: {
            "instructions": 'Pass input_images=[first_frame, last_frame].\n  Say """end""" \\ once.',
        })

    binding = tool_fs.ToolBinding(
        func_name="flf",
        module="flf",
        task_type="image-to-video",
        tool_id="comfyui:flf",
        descriptor=InstructedDescriptor(
            name="FLF",
            description="Start and end frames.",
            task_types=["image-to-video"],
            parameter_schema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "input_images": {
                        "type": "array",
                        "description": "Item 1: First frame. Item 2: Optional last frame.",
                    },
                },
                "required": ["prompt", "input_images"],
            },
        ),
    )
    text, _ = tool_fs.render_tool_stub(binding)
    tree = ast.parse(text)
    doc = ast.get_docstring(next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)))
    assert 'Usage: Pass input_images=[first_frame, last_frame]. Say """end""" \\ once.' in doc
    assert "input_images: Item 1: First frame. Item 2: Optional last frame." in doc


def test_structured_media_param_documents_item_fields():
    """A keyframes-style list[dict] can't show its fields in the annotation, so the
    stub documents each one, including that media fields take an id or a path."""
    binding = tool_fs.ToolBinding(
        func_name="h3_r2v",
        module="h3_r2v",
        task_type="reference-to-video",
        tool_id="comfyui:h3-r2v",
        descriptor=FakeDescriptor(
            name="H3 R2V",
            description="References to video.",
            task_types=["reference-to-video"],
            parameter_schema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "keyframes": {
                        "type": "array",
                        "x-control": "keyframes",
                        "description": "Pin stills or clips.",
                        "items": {
                            "type": "object",
                            "required": ["media", "at"],
                            "properties": {
                                "media": {"type": "string", "x-media": ["image", "video"],
                                          "description": "A still or a video."},
                                "at": {"type": "number", "description": "Seconds into the output."},
                                "sound": {"type": "boolean"},
                            },
                        },
                    },
                },
                "required": ["prompt"],
            },
        ),
    )
    text, _ = tool_fs.render_tool_stub(binding)
    ast.parse(text)
    assert "keyframes: list[dict] = []" in text
    assert "keyframes[].media (str, required, library media id or workspace path): A still or a video." in text
    assert "keyframes[].at (float, required): Seconds into the output." in text
    assert "keyframes[].sound (bool)" in text
    # The description's own period isn't doubled before the field notes.
    assert "Pin stills or clips. keyframes[].media" in text


def _lora_binding_name(root: Path) -> str:
    return next(p for p in (root / "lora-notes").iterdir()).name


def test_lora_notes_file_appears_changes_and_goes_away(tmp_path: Path):
    reg = _registry()
    manifest = tool_fs.build_manifest(reg)
    tool_id = next(b.tool_id for b in manifest.iter_bindings() if "loras" in b.descriptor.parameter_schema["properties"])
    note = {"value": "lora_1", "trigger_words": ["ohwx mara"], "notes": "A person."}

    root = tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100)
    assert not (root / "lora-notes").exists()

    tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100, lora_notes={tool_id: [note]})
    name = _lora_binding_name(root)
    text = (root / "lora-notes" / name).read_text()
    assert "lora_1" in text and "ohwx mara" in text and "A person." in text
    assert any(f".stimma/lora-notes/{name}" in p.read_text() for p in (root / "tools").rglob("*.py"))

    changed = {**note, "notes": "Changed."}
    tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100, lora_notes={tool_id: [changed]})
    assert "Changed." in (root / "lora-notes" / name).read_text()

    tool_fs.materialize_tool_fs(reg, tmp_path, enum_threshold=100)
    assert not list((root / "lora-notes").iterdir())
    assert not any("lora-notes/" in p.read_text() for p in (root / "tools").rglob("*.py"))


@pytest.mark.asyncio
async def test_listed_names_import_even_when_the_live_registry_moved(tmp_path: Path):
    """A tool listed under a provider suffix keeps that name at run time.

    With two providers listing the same tool, the second copy is listed with a
    suffix. If the first provider drops out of the live registry before the code
    runs, rebuilding names from the registry would rename the second copy and
    the listed import would fail.
    """
    full = _registry()
    tool_fs.materialize_tool_fs(full, tmp_path)
    listed = tool_fs.build_manifest(full).by_module["text_to_image"]
    suffixed = next(fn for fn, b in listed.items() if b.tool_id == "replicate:flux-klein-9b")
    assert suffixed != "flux_klein_9b"

    moved = FakeRegistry(
        [t for t in full.tools if t[0] != "comfyui:flux-klein-9b"]
        + [("comfyui:new-tool", None, FakeDescriptor(
            name="New", description="Added after the catalog was written.",
            task_types=["text-to-image"], parameter_schema=_t2i_schema()))]
    )
    calls: list[str] = []

    class FakeSDK:
        async def _dispatch_tool(self, tool_id, _task_type=None, **kwargs):
            calls.append(tool_id)

    m = tool_fs.listed_manifest(moved, tmp_path)
    mod = tool_fs.build_tools_namespace(FakeSDK(), m)["stimma.tools.text_to_image"]
    await getattr(mod, suffixed)(prompt="x")
    await getattr(mod, "flux_klein_9b")(prompt="x")
    await getattr(mod, "new_tool")(prompt="x")
    assert calls == ["replicate:flux-klein-9b", "comfyui:flux-klein-9b", "comfyui:new-tool"]

    # No snapshot yet: bind from the live registry.
    assert tool_fs.listed_manifest(moved, tmp_path / "empty").by_module["text_to_image"]["flux_klein_9b"].tool_id \
        == "replicate:flux-klein-9b"
