"""Official MCP SDK transport with an immutable authenticated profile context."""

from __future__ import annotations
import json
import os
import traceback
from contextlib import asynccontextmanager
from urllib.parse import urlparse
import jsonschema
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Tool, ToolAnnotations, TextContent, CallToolResult
from starlette.requests import Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from core.logging import get_logger
from core.profile_context import ProfileScope
from database_registry import get_database_registry
from .access import access, McpError
from . import jobs, workspace
from .operations import descriptors, FAMILIES, ACCESS_HELP

from .logging import protect_sdk_logs
from user_agent import get_app_version

protect_sdk_logs()

server = Server(
    "Stimma",
    version=get_app_version(),
    instructions="This server is one Stimma profile: its media library, generation tools, projects, collections and chats. "
    "Use tools_search, tools_inspect and tools_run when you know the operation; use agent_start when you want Stimma to choose tools and creatively iterate from a brief. "
    "Use content_update to create and revise editable videos, prints, contact sheets, Elements, sets, grids, sprites, packages, layouts and documents. Use content_get to inspect them, check video timelines or discover recipes and drawing operations. "
    "For writes, generate request_key yourself (any unique string, e.g. a UUID), at the top level. Reuse it only for identical retries. "
    "tools_run, agent_start and content_update return a job. Poll jobs_get until a terminal state; never resubmit to check progress. "
    "If jobs_get reports input_required, the job is waiting on you: answer with interaction_respond (relay permission questions to the user). "
    "Results carry asset and media refs. Use media_read for a quick look and media_export for a download link that works with a plain GET or in a browser. "
    "Download original files into your project before using them elsewhere: download URLs expire and are not hosting URLs. "
    "To save an external edit, POST to upload_url with X-Stimma-Stage: true, then content_update with format file, source_ref for the uploaded bytes and source_refs for the library inputs you used."
    + ACCESS_HELP,
)
manager: StreamableHTTPSessionManager


def obj(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def string(description="", **kw):
    return {"type": "string", "description": description, **kw}


def array(items, maximum=200):
    return {"type": "array", "items": items, "maxItems": maximum}


KEY = string(
    "Generate your own unique string (for example a UUID) for this top-level field; it is not a server-issued ref. If the response is lost, retry with the same value and you get the same result; use a new value for new work.",
    minLength=1,
    maxLength=128,
)
REF = string("Opaque reference returned by Stimma, e.g. asset:…, media:…, job:…. Copy it exactly; never invent one.", minLength=1)
TOOLS = {
    "workspace_get": (
        "Show which profile this connection is bound to and whether it needs a PIN (requires_pin). Also returns upload_url, a link for putting a local file into the library with a plain POST. Cheap; call it first.",
        obj({}),
        False,
    ),
    "access_open": (
        "Unlock a PIN-protected profile with a PIN the user gave you. Never guess or retry a rejected PIN. Not needed when workspace_get reports requires_pin false.",
        obj({"pin": string(maxLength=72)}),
        True,
    ),
    "access_lock": (
        "Lock this connection again and cancel any jobs it started. Only meaningful on a PIN-protected profile.",
        obj({}),
        True,
    ),
    "assets_get": (
        "Get full details for specific assets by ref.",
        obj({"refs": array(REF)}, ["refs"]),
        False,
    ),
    "catalog_get": (
        "List markers, tags, sources, skills, formats, saved views or reusable Elements. Scope elements, saved_views and read-only implicit_markers by project_ref. Pass a saved view's filters to assets_query. Use content_get to inspect an Element.",
        obj(
            {
                "kind": {
                    "enum": [
                        "markers",
                        "implicit_markers",
                        "elements",
                        "tags",
                        "sources",
                        "skills",
                        "formats",
                        "saved_views",
                    ]
                },
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "project_ref": REF,
                "query": string("Search Element names, kinds, descriptions and tags.", maxLength=500),
            },
            ["kind"],
        ),
        False,
    ),
    "tools_search": (
        "Find generation tools by name or task type. Supply project_ref to apply that project's tool permissions. Use returned tool_refs in tools_inspect and tools_run.",
        obj(
            {
                "query": string(),
                "task_type": string(),
                "project_ref": REF,
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            }
        ),
        False,
    ),
    "tools_inspect": (
        "Get a tool's parameter schema and schema_version. Optionally select fields or refresh the provider catalog. Large enums can be searched with tools_options.",
        obj({"tool_ref": REF, "fields": array(string(), 100), "refresh": {"type": "boolean", "default": False}, "include_options": {"type": "boolean", "default": False}}, ["tool_ref"]),
        False,
    ),
    "tools_run": (
        "Run a generation tool. Use task_type to select a mode for multi-task tools. A single run or chain can save its last output as a new version with target_asset_ref and expected_current_revision. If the target changes during generation, the result is kept as a new asset. Poll jobs_get and answer input_required with interaction_respond.",
        obj(
            {
                "tool_ref": REF,
                "schema_version": string(),
                "parameters": {"type": "object"},
                "project_ref": REF,
                "request_key": KEY,
            },
            ["tool_ref", "schema_version", "request_key"],
        ),
        True,
    ),
    "agent_start": (
        "Have Stimma's own agent do creative work from a brief: it picks tools, generates, reviews and iterates in a chat the user can see. Supply relevant context from your other systems in the brief. Returns a job; poll jobs_get and answer any input_required. The result identifies final outputs and includes the agent's completion summary and limitations. Prefer tools_run when you already know the exact tool and parameters.",
        obj(
            {
                "brief": string("What to make, in plain language, as you would tell a designer.", minLength=1, maxLength=32000),
                "media_refs": array(REF),
                "project_ref": REF,
                "request_key": KEY,
            },
            ["brief", "request_key"],
        ),
        True,
    ),
    "agent_continue": (
        "Continue a delegated chat after the turn finishes. Add references for this turn, including new media or an Element.",
        obj(
            {
                "job_ref": REF,
                "controller_version": {"type": "integer", "minimum": 1},
                "message": string(minLength=1, maxLength=32000),
                "request_key": KEY,
            },
            ["job_ref", "controller_version", "message", "request_key"],
        ),
        True,
    ),
    "jobs_get": (
        "Get a job's state and result. Delegated results contain outputs explicitly marked final by the agent, a summary including reported limitations, and shortfalls detected from the requested count. Succeeded means execution ended, not creative approval. Terminal states include succeeded, failed, cancelled, interrupted and control_changed. When state is input_required, answer with interaction_respond; the job does not continue until you do. Use next_cursor as after to read only new events.",
        obj(
            {"job_ref": REF, "after": {"type": "integer", "minimum": 0, "default": 0}},
            ["job_ref"],
        ),
        False,
    ),
    "jobs_cancel": (
        "Cancel a job. Work a provider already finished is not undone or refunded.",
        obj({"job_ref": REF}, ["job_ref"]),
        True,
    ),
    "interaction_respond": (
        "Answer the interaction in jobs_get. For a permission request, ask the user and relay approved true/false. For a question give answer text or zero-based choice_indices (one per question in order). Copy job_ref, controller_version and interaction_ref from the latest jobs_get.",
        obj(
            {
                "job_ref": REF,
                "controller_version": {"type": "integer", "minimum": 1},
                "interaction_ref": REF,
                "version": {"const": 1, "description": "Optional; always 1."},
                "response": obj(
                    {
                        "approved": {"type": "boolean", "description": "For permission questions: the user's decision."},
                        "answer": string("For free-text questions.", maxLength=32000),
                        "choice_indices": {**array({"type": "integer", "minimum": 0}), "minItems": 1},
                    }
                ),
                "request_key": KEY,
            },
            [
                "job_ref",
                "controller_version",
                "interaction_ref",
                "response",
                "request_key",
            ],
        ),
        True,
    ),
    "media_read": (
        "Look at an image, an evenly spaced strip of video frames or a small text document inline. For the full-resolution file use media_export.",
        obj({"ref": REF}, ["ref"]),
        False,
    ),
    "media_export": (
        "Get a download link for the original file (a ZIP for a directory). The link needs no key or headers: curl -o it, or open it in a browser. It is bound to this connection and stops working at the UTC time in its expires parameter (4 hours); nothing is written to disk for you.",
        obj({"ref": REF}, ["ref"]),
        False,
    ),
}

# References pin media at acceptance; labels and deliverables become ordinary
# task context for the existing agent, never an independent planning runtime.
TOOLS["agent_start"][1]["properties"].update(
    {
        "references": array(
            obj(
                {
                    "ref": REF,
                    "role": string(maxLength=80),
                    "note": string(maxLength=2000),
                },
                ["ref"],
            )
        ),
        "skills": array(string(), 50),
        "deliverables": obj(
            {
                "kind": string(maxLength=80),
                "count": {"type": "integer", "minimum": 1, "maximum": 1000},
                "width": {"type": "integer", "minimum": 1},
                "height": {"type": "integer", "minimum": 1},
                "formats": array(string(), 20),
                "preserve": string(maxLength=4000),
            }
        ),
        "interaction": {
            "enum": ["ask_when_needed", "unattended"],
            "default": "ask_when_needed",
            "description": "unattended: the agent avoids asking questions where it can. Tool permission requests still arrive via jobs_get either way.",
        },
    }
)
TOOLS["agent_continue"][1]["properties"]["references"] = TOOLS["agent_start"][1]["properties"]["references"]
TOOLS["tools_options"] = (
    "Search the allowed values of a tool parameter that has many options (models, LoRAs, presets…).",
    obj(
        {
            "tool_ref": REF,
            "parameter": string(),
            "query": string(maxLength=100),
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
        },
        ["tool_ref", "parameter", "query"],
    ),
    False,
)
transform = {
    "oneOf": [
        obj(
            {
                "action": {"const": "resize"},
                "width": {"type": "integer", "minimum": 1, "maximum": 16384},
                "height": {"type": "integer", "minimum": 1, "maximum": 16384},
            },
            ["action", "width", "height"],
        ),
        obj(
            {
                "action": {"const": "crop"},
                "box": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0},
                    "minItems": 4,
                    "maxItems": 4,
                },
            },
            ["action", "box"],
        ),
        obj(
            {"action": {"const": "rotate"}, "degrees": {"enum": [90, 180, 270]}},
            ["action", "degrees"],
        ),
        obj({"action": {"enum": ["flip_horizontal", "flip_vertical"]}}, ["action"]),
    ]
}
content_common = {
    "source_ref": REF,
    "source_refs": {
        **array(REF),
        "description": "Library inputs used to make this content, in source order. Independent of source_ref, which supplies the file bytes. Omit to use source_ref as the provenance source.",
    },
    "note": string("What you did and why, in one line, e.g. 'Desaturated with ImageMagick for the print version'. Shown in the asset's lineage and version history.", maxLength=500),
    "target_asset_ref": REF,
    "expected_current_revision": REF,
    "project_ref": REF,
    "request_key": KEY,
}
content_variants = [
    obj(
        {**content_common, "format": {"const": "file"}},
        ["format", "source_ref", "request_key"],
    ),
    obj(
        {
            **content_common,
            "format": {"const": "image"},
            "transforms": array(transform, 20),
        },
        ["format", "source_ref", "transforms", "request_key"],
    ),
    obj(
        {
            **content_common,
            "format": {"enum": ["svg", "markdown"]},
            "text": string(maxLength=512000),
        },
        ["format", "text", "request_key"],
    ),
    obj(
        {
            **content_common,
            "format": {"const": "layout"},
            "files": array(
                obj(
                    {"name": string(maxLength=200), "text": string(maxLength=128000)},
                    ["name", "text"],
                ),
                100,
            ),
        },
        ["format", "files", "request_key"],
    ),
]

file_entry = obj({"name": string(maxLength=200), "text": string(maxLength=128000), "source_ref": REF,
                  "replace": string(maxLength=200)}, ["name"])
file_entry["oneOf"] = [{"required": ["text"]}, {"required": ["source_ref"]}]
content_variants[-1]["properties"]["files"] = array(file_entry, 100)
content_variants[-1]["properties"]["remove_files"] = array(string(maxLength=200), 100)
content_variants.append(obj({**content_common, "format": {"const": "restore"}, "revision_ref": REF}, ["format", "revision_ref", "target_asset_ref", "expected_current_revision", "request_key"]))
for kind in ("set", "grid"):
    props = {**content_common, "format": {"const": kind}, "title": string(maxLength=200),
             "description": string(maxLength=4000),
             "members": {**array(REF, 2000), "minItems": 1, "description": "Complete ordered member list. For grids, row-major. To add/remove/reorder or extend, inspect content_get and submit the new list with a revision guard."}}
    required = ["format", "members", "request_key"]
    if kind == "grid":
        header = {"oneOf": [string(maxLength=500), {
            "type": "object", "minProperties": 1, "maxProperties": 8,
            "additionalProperties": {"oneOf": [string(maxLength=500), {"type": "number"}]},
        }]}
        named = (" Text, or named values when this side covers several parameters: {\"Steps\": 500, \"LoRA\": \"Chard\"}. "
                 "Each name with more than one value becomes toggles above the grid. Use the same names on every header; "
                 "the last one changes from line to line.")
        props.update(row_headers={**array(header, 200), "minItems": 1, "description": "One per row." + named},
                     col_headers={**array(header, 200), "minItems": 1, "description": "One per column." + named})
        required += ["row_headers", "col_headers", "title"]
    content_variants.append(obj(props, required))
content_variants.append(obj({**content_common, "format": {"const": "package"},
    "title": string(maxLength=200), "cover": string("Authored cover HTML; required on new packages. Inspect recipes with content_get.", maxLength=512000),
    "tile_ref": REF,
    "members": array(obj({"ref": REF, "id": string(maxLength=100), "role": string(maxLength=100),
                           "replace": string("Existing member id to replace.", maxLength=100)}, ["ref"]), 2000),
    "files": array(file_entry, 100),
    "runs": array({"oneOf": [obj({"recipe": string(), "inputs": {"type": "object", "additionalProperties": {"type": "string"}}, "params": {"type": "object"}}, ["recipe", "inputs"]),
                                obj({"rerun": string(), "params": {"type": "object"}}, ["rerun"])]}, 100),
}, ["format", "request_key"]))
sprite_ref = obj({"ref": REF, "format": string(), "frame_indices": array({"type": "integer", "minimum": 0}, 10000)}, ["ref"])
sprite_animation = {"type": "object", "properties": {"name": string(), "direction": {"enum": ["south", "southwest", "west", "northwest", "north", "northeast", "east", "southeast", None]},
    "animation": sprite_ref, "anchor": sprite_ref, "source_video": sprite_ref,
    "loop": {"enum": ["loop", "once", "pingpong"]}, "frame_count": {"type": "integer", "minimum": 1},
    "frames": array({"type": "object"}, 10000), "fps": {"type": "number", "exclusiveMinimum": 0}},
    "required": ["name", "animation", "loop", "frame_count", "frames"]}
content_variants.append(obj({**content_common, "format": {"const": "sprite"}, "document": {
    "type": "object", "properties": {"type": {"const": "sprite"}, "version": {"const": 1}, "title": string(),
        "anchor": obj({"x": {"type": "number", "minimum": 0, "maximum": 1}, "y": {"type": "number", "minimum": 0, "maximum": 1}}, ["x", "y"]),
        "base_image": sprite_ref, "base_image_nobg": sprite_ref, "portrait": sprite_ref, "animations": array(sprite_animation)},
    "required": ["type", "version", "title", "anchor", "animations"]}}, ["format", "document", "request_key"]))
content_variants.append(obj({**content_common, "format": {"const": "export"},
    "output_format": {"enum": ["html", "pdf", "print-pdf", "png", "atlas-hash", "atlas-array", "godot", "unity", "unreal", "gamemaker", "rpgmaker", "defold", "libgdx", "cocos2d", "frames", "grid-sheet", "strips", "stills", "gif", "webp", "apng", "mp4"]},
    "options": obj({"animations": array(string()), "directions": array(string()),
        "trim": {"type": "boolean"}, "padding": {"type": "integer", "minimum": 0, "maximum": 64},
        "extrude": {"type": "integer", "minimum": 0, "maximum": 64}, "scale": {"type": "integer", "minimum": 1, "maximum": 8},
        "power_of_two": {"type": "boolean"}, "max_sheet_size": {"type": "integer", "minimum": 1, "maximum": 16384},
        "background": string(), "image_format": {"enum": ["png", "jpg", "webp"]}, "walk": string(),
        "sizes": array({"type": "integer", "minimum": 1, "maximum": 4096}, 20)}),
    "dpi": {"type": "number", "minimum": 10, "maximum": 1200,
            "description": "10–384 for layout PNG. Use 300 or 600 for print-pdf from a physical print, omit for layouts and edited prints."},
    "bleed": {"type": "number", "minimum": 0, "description": "Bleed in inches for print-pdf."},
    "crop_marks": {"type": "boolean", "description": "Include crop marks in print-pdf."},
    "width": {"type": "integer", "minimum": 240, "maximum": 2560},
}, ["format", "source_ref", "output_format", "request_key"]))
take = obj({"ref": REF, "label": string(maxLength=200),
            "marks": {"type": "object", "additionalProperties": {"type": "number", "minimum": 0}}}, ["ref"])
takes = {**array(take, 100), "minItems": 1}
video_fields = {
    "program": string("A @production program. Omit to keep the source video's program.", minLength=1, maxLength=128000),
    "slots": {"type": "object", "maxProperties": 100, "propertyNames": {"minLength": 1, "maxLength": 200},
              "description": "Map slot names to lists of takes to append, or {replace: [...]} to replace a slot's takes.",
              "additionalProperties": {"oneOf": [takes, obj({"replace": takes}, ["replace"])]}},
    "choose": {"type": "object", "additionalProperties": {"type": ["integer", "string"]},
               "description": "Slot name to take id (t1, t2, ...) or zero-based index, -1 for the last take."},
    "edits": obj({"params": {"type": "object"}, "overrides": {"type": "object", "additionalProperties": {"type": ["object", "null"]}},
                  "takes": {"type": "object", "additionalProperties": {"type": ["string", "null"]}},
                  "order": {**array(string(), 5000), "type": ["array", "null"]}}),
}
revision_fields = {k: content_common[k] for k in ("target_asset_ref", "expected_current_revision", "project_ref", "request_key", "note")}
revision_fields["title"] = string(maxLength=200)
print_edge = {"type": "integer", "minimum": 1, "maximum": 16384}
content_variants.append(obj({
    **revision_fields, "format": {"const": "print"}, "source_ref": REF,
    "program": string("Source of one @dd.program. Omit to re-render a saved print.", minLength=1, maxLength=512000),
    "props": {"type": "object", "description": "Named controls. For an image use {ref: SIGNED_REF}, or a list of those for an image list."},
    "palettes": array(obj({"name": string(maxLength=40), "colors": {"type": "object", "additionalProperties": string()}},
                          ["name", "colors"]), 12),
    "seed": {"type": "integer"}, "t": {"type": "number"},
    "width": print_edge, "height": print_edge, "long_edge": print_edge, "dpi": {"type": "number", "exclusiveMinimum": 0},
}, ["format", "request_key"]))
content_variants.append(obj({**revision_fields, "format": {"const": "video"},
                             "source_ref": REF, **video_fields}, ["format", "request_key"]))
frame_count = {"type": "integer", "minimum": 0}
content_variants.append(obj({**revision_fields, "format": {"const": "join_video"},
    "segments": {**array(obj({"ref": REF, "trim_head": frame_count, "trim_tail": frame_count,
                              "overlap": frame_count}, ["ref"]), 100), "minItems": 1,
                 "description": "Ordered matching clips. Cuts and duplicate frames to skip at the head (overlap) are integer frame counts."}},
    ["format", "segments", "request_key"]))
element_member = obj({
    "key": string("Stable name like face-front.", maxLength=64),
    "ref": string("An asset ref follows revisions. A media or revision ref embeds exact media."),
    "title": string(maxLength=500), "labels": array(string(maxLength=200)),
    "status": {"enum": ["canonical", "candidate", "rejected"]}, "conditional": {"type": "boolean"},
    "usage_hint": string(maxLength=4000), "provenance": string(maxLength=4000),
}, ["key", "ref"])
element_lora = obj({"key": string(maxLength=64), "fingerprint": string(), "display_name": string(),
                    "default_weight": {"type": "number"}, "trigger": string(), "usage_hint": string()}, ["key"])
content_variants.append(obj({
    **revision_fields, "format": {"const": "element"}, "kind": string(maxLength=200),
    "description": string(maxLength=4000), "tags": array(string(maxLength=200)),
    "instructions": string(maxLength=128000), "cover_member_key": {"type": ["string", "null"]},
    "media_menu": {**array(element_member), "description": "Complete ordered menu of reference media. Omit to preserve it."},
    "loras": array(element_lora),
    "files": {**array(file_entry, 100), "description": "Companion files with names below files/, e.g. files/guide.txt."},
    "remove_files": array(string(maxLength=200), 100),
}, ["format", "request_key"]))
content_variants.append(obj({
    **revision_fields, "format": {"const": "sheet"},
    "html": string("Contact sheet HTML with stable element ids. Use <stimma-media id=\"hero\" ref=\"SIGNED_REF\">, <stimma-compare a=\"...\" b=\"...\">, sections and review controls.", maxLength=2097152),
}, ["format", "html", "request_key"]))
TOOLS["content_get"] = (
    "Read an Element's instructions, media and outputs, a contact sheet's HTML and review, or a print's source and controls. Use print_help for drawing operations. "
    "Inspect editable videos, sets, labeled grids, package manifests/covers, layouts and documents. Use video_help for the program API, video_check to check a timeline without rendering, recipes for package recipe schemas, revisions for saved versions. "
    "Use transcript for what is said in an audio or video asset, with a start and end in seconds for each word.",
    {"type": "object", "oneOf": [
        obj({"action": {"const": "recipes"}}, ["action"]),
        obj({"action": {"const": "print_help"}, "topic": string(maxLength=200)}, ["action"]),
        obj({"action": {"const": "video_help"}}, ["action"]),
        obj({"action": {"const": "video_check"}, "source_ref": REF, **video_fields}, ["action"]),
        obj({"action": {"enum": ["inspect", "revisions", "transcript"]}, "ref": REF}, ["ref"]),
    ]}, False)

TOOLS["content_update"] = (
    "Use print for an editable drawing, and export with output_format print-pdf for a press-ready PDF from a physical print or layout. "
    "Use element for reusable library ingredients with instructions, media and companion files. Use sheet for a reviewable contact sheet. "
    "When workspace_get reports productions_enabled, use video to render an editable MP4 from a program and named takes, or adjust edits on a saved video. See content_get video_help and video_check first. Use join_video for frame-accurate trims and concatenation. "
    "Save content as an asset or revision. Use format file and source_ref to save uploaded image/video/audio/SVG media without re-encoding (SVG retains normal sanitization). Stage an upload with X-Stimma-Stage: true to avoid an intermediate library asset. source_refs names the original library inputs used in an external edit or composite; note explains the change. Sets and grids take ordered member refs and grid headers. Sprites accept a document with opaque ref fields for source/animation media. Packages take members, recipe runs, files and an authored HTML cover; source_ref opens an existing package for edits. Layout files accept text or source_ref for binary assets. Format export renders layouts/packages or exports portable HTML/PDF. Format image applies resize/crop/rotate/flip transforms. SVG/Markdown/layout accept text. To revise, pass target_asset_ref and its expected_current_revision; otherwise create a new asset. Format restore restores revision_ref with target_asset_ref and expected_current_revision. Layout source_ref preserves existing files while files replaces/adds and remove_files removes named files. Always give a note.",
    {"type": "object", "oneOf": content_variants},
    True,
)

def _prompt_handling_properties():
    # They describe how the prompt parameter is read, not a provider knob, so they sit
    # beside parameters and apply to every batch item (never to chain steps).
    from agent.v2.prompt_handling import DRAW_SEED_DOC, ENHANCE_DOC, KEEP_CHOICES_DOC, VARY_DOC

    return {
        "enhance_prompt": {"type": "boolean", "description": ENHANCE_DOC},
        "vary": {"type": "boolean", "default": False, "description": VARY_DOC + " Speech, music, sound and most image editing tools can't vary and refuse it."},
        "keep_choices": {"type": "object", "description": KEEP_CHOICES_DOC},
        "draw_seed": {"type": "integer", "minimum": 0, "description": DRAW_SEED_DOC},
    }


TOOLS["tools_run"][1]["properties"].update(
    {
        **_prompt_handling_properties(),
        "task_type": string("One of the tool's advertised task_types."),
        "target_asset_ref": REF,
        "expected_current_revision": REF,
        "note": content_common["note"],
        "batch": {**array({"type": "object"}, 200), "minItems": 1, "description": "Each item is a complete parameter object, not a patch. Omit parameters when using batch. Items execute sequentially; jobs_get returns completed outputs and counts while running."},
        "title": string("Name shown on the job chat.", maxLength=200),
        "batch_labels": {**array(string("Your label for this batch item, e.g. France.", maxLength=200), 200), "description": "Optional labels in the same order and number as batch. Returned on successes, failures and retries; labels are never sent to the generation tool."},
        "chain": array(
            obj(
                {
                    "tool_ref": REF,
                    "schema_version": string(),
                    "task_type": string(),
                    "parameters": {"type": "object"},
                    "input_from_previous": string(
                        "Media parameter receiving the previous step’s saved output."
                    ),
                },
                ["tool_ref", "schema_version", "parameters"],
            ),
            30,
        ),
    }
)
TOOLS["jobs_retry"] = (
    "Retry the failed items of a tools_run batch. Items that succeeded are kept; items whose outcome is unknown are not retried.",
    obj({"job_ref": REF, "request_key": KEY}, ["job_ref", "request_key"]),
    True,
)

_catalog = None


def catalog():
    global _catalog
    if _catalog is None:
        result = descriptors()
        from .operations import _strip_titles

        for name, (description, schema, write) in TOOLS.items():
            result.append(
                Tool(
                    name=name,
                    description=description,
                    inputSchema=_strip_titles(schema),
                    annotations=ToolAnnotations(
                        readOnlyHint=not write,
                        destructiveHint=write,
                        idempotentHint=name != "access_open",
                        openWorldHint=name
                        in ("agent_start", "agent_continue", "tools_run"),
                    ),
                )
            )
        for name, binding, description in [
            (
                "assets_query",
                workspace.query_binding,
                "Find and count library assets. Scope to a known project first. Use similar_to_text for visual appearance, prompt_query for generation instructions. Tags, markers and collection sections carry explicit organization or approval; similarity and recency do not imply approval. Preview a shortlist with media_read before choosing inputs.",
            ),
            (
                "lineage_get",
                workspace.lineage_binding,
                "See how a piece of media was made: its sources, the tool and parameters used, and what was derived from it.",
            ),
        ]:
            result.append(
                Tool(
                    name=name,
                    description=description,
                    inputSchema=binding.schema(),
                    annotations=ToolAnnotations(readOnlyHint=True),
                )
            )
        _catalog = {tool.name: tool for tool in result}
    return _catalog


@server.list_tools()
async def list_tools():
    return list(catalog().values())


def variants_by(variants, discriminator):
    result = {}
    for variant in variants:
        field = variant.get("properties", {}).get(discriminator, {})
        for option in field.get("enum", [field.get("const")]):
            if isinstance(option, str):
                result[option] = variant
    return result


def coerce_scalars(value, schema):
    """Read "1" as 1 and "true" as true where the schema wants a number or bool.

    Assistants routinely quote numbers they copied out of a previous result.
    Rejecting `"version": "1"` teaches them nothing and stalls the job; the
    intent is unambiguous, so accept it. Anything else is left for the
    validator to name.
    """
    if not isinstance(schema, dict):
        return value
    if isinstance(value, dict):
        schema = selected_schema(schema, value)
        props = schema.get("properties", {})
        return {
            key: coerce_scalars(item, props.get(key, schema.get("additionalProperties")))
            for key, item in value.items()
        }
    if isinstance(value, list) and "items" in schema:
        return [coerce_scalars(item, schema["items"]) for item in value]
    if isinstance(value, str):
        kind = schema.get("type")
        const = schema.get("const")
        wants_int = kind == "integer" or (kind is None and isinstance(const, int) and not isinstance(const, bool))
        wants_number = kind == "number" or (kind is None and isinstance(const, float))
        wants_bool = kind == "boolean" or isinstance(const, bool)
        text = value.strip()
        if wants_int and text.lstrip("-").isdigit():
            return int(text)
        if wants_number:
            try:
                return float(text)
            except ValueError:
                return value
        if wants_bool and text.lower() in ("true", "false"):
            return text.lower() == "true"
    return value


def selected_schema(schema, arguments):
    """Validate the requested branch, never an unrelated action's best-match error."""
    if isinstance(arguments, dict):
        for discriminator in ("action", "format"):
            if not isinstance(arguments.get(discriminator), str):
                continue
            variant = variants_by(schema.get("oneOf", []), discriminator).get(arguments[discriminator])
            if variant:
                return {**variant, **({"$defs": schema["$defs"]} if "$defs" in schema else {})}
    return schema


async def dispatch(caller, name, arguments):
    if name not in catalog():
        raise McpError("unknown_tool", "Unknown tool.")
    schema = selected_schema(catalog()[name].inputSchema, arguments)
    arguments = coerce_scalars(arguments, schema)
    jsonschema.validate(arguments, schema)
    if name == "access_open":
        return await access.open(caller, arguments.get("pin"))
    if name == "access_lock":
        await jobs.revoke(caller.profile_id, caller.client_id)
        return access.status(caller)
    if name == "workspace_get":
        from config import get_settings

        from .transfers import upload_link, HOW_TO_UPLOAD

        profile = get_settings().get_profile(caller.profile_id)
        status = access.status(caller)
        result = {"profile_name": profile.name, "profile_id": profile.id, **status}
        if not status["locked"]:
            result["upload_url"] = upload_link(caller)
            result["how_to_upload"] = HOW_TO_UPLOAD
            from productions.switch import productions_enabled

            db = get_database_registry().get_database(caller.profile_id)
            with ProfileScope(caller.profile_id):
                async with db.async_session_maker() as session:
                    result["productions_enabled"] = await productions_enabled(session)
        return result
    access.require(caller, activity=name != "jobs_get")
    db = get_database_registry().get_database(caller.profile_id)
    args = dict(arguments)
    with ProfileScope(caller.profile_id):
        if name in ("agent_start", "tools_run", "content_update"):
            return await jobs.accept(caller, name, args.pop("request_key"), args)
        if name == "jobs_get":
            return await jobs.get(caller, args["job_ref"], args.get("after", 0))
        if name == "jobs_retry":
            return await jobs.retry(caller, args["job_ref"], args["request_key"])
        if name == "jobs_cancel":
            return await jobs.cancel(caller, args["job_ref"])
        if name in ("agent_continue", "interaction_respond"):
            response = args.get("response")
            if response is not None:
                response = {**response, "scope": "once"}
            return await jobs.control(
                caller,
                args["job_ref"],
                args["controller_version"],
                args["request_key"],
                message=args.get("message"),
                references=args.get("references"),
                interaction_ref=args.get("interaction_ref"),
                response=response,
            )
        if name in FAMILIES:
            _, variants = FAMILIES[name]
            binding = variants[args.pop("action")]
            key = args.pop("request_key", None)
            if binding.write:
                return await jobs.mutate(
                    caller,
                    name + ":" + binding.function,
                    key,
                    args,
                    lambda session: binding.run(caller, args, session),
                )
            async with db.async_session_maker() as session:
                return await binding.run(caller, args, session)
        async with db.async_session_maker() as session:
            if name == "content_get":
                from .documents import inspect
                return await inspect(caller, args, session)
            if name == "assets_get":
                return await workspace.assets_get(caller, args["refs"], session)
            if name == "catalog_get":
                return await workspace.catalog(
                    caller, args["kind"], args.get("offset", 0), session,
                    project_ref=args.get("project_ref"), query=args.get("query"),
                )
            if name == "tools_search":
                return await workspace.tools_search(
                    caller,
                    args.get("query", ""),
                    args.get("task_type"),
                    args.get("offset", 0),
                    session,
                    project_ref=args.get("project_ref"),
                )
            if name == "tools_options":
                tool_id, _, _ = await workspace.tool_descriptor(
                    caller, args["tool_ref"]
                )
                from routes.tools import search_tool_options, SearchToolOptionsRequest

                return await search_tool_options(
                    SearchToolOptionsRequest(
                        full_tool_id=tool_id,
                        parameter=args["parameter"],
                        query=args["query"],
                        limit=args.get("limit", 50),
                    )
                )
            if name == "tools_inspect":
                return await workspace.tools_inspect(caller, args["tool_ref"], fields=args.get("fields"), refresh=args.get("refresh", False), include_options=args.get("include_options", False))
            if name in ("assets_query", "lineage_get"):
                binding = {
                    "assets_query": workspace.query_binding,
                    "lineage_get": workspace.lineage_binding,
                }[name]
                return await binding.run(caller, args, session)
            if name == "media_read":
                return await workspace.preview(caller, args["ref"], session)
            if name == "media_export":
                from .transfers import offer

                return await offer(caller, args["ref"], session)
    raise McpError("unknown_tool", "Unknown tool.")


log = get_logger(__name__)


def client_origin(request):
    """The origin the assistant reached us through, for URLs we hand back.

    Behind the desktop relay the request's own Host is the device's loopback
    listener, which the assistant cannot reach; the relay forwards the address
    it was called on instead.
    """
    host = request.headers.get("x-forwarded-host") or request.url.netloc
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{scheme}://{host}"


def schema_problem(exc):
    """Name the field and the constraint it broke, without echoing the input.

    Input values can include PINs, so only schema-side facts and key names
    appear here. "controller_version: must satisfy type \"integer\"" is what
    an assistant needs to fix its call; "does not match" is not.
    """
    where = "/".join(str(part) for part in exc.absolute_path) or "arguments"
    if exc.validator == "required":
        present = exc.instance if isinstance(exc.instance, dict) else {}
        missing = [key for key in exc.validator_value if key not in present]
        return f"{where}: missing required {', '.join(missing)}." + (" Generate a unique request_key string yourself (e.g. a UUID), at the top level. Reuse it only to retry identical input; new work needs a new key." if "request_key" in missing else "")
    if exc.validator == "additionalProperties":
        known = set(exc.schema.get("properties", {}))
        extra = sorted(k for k in exc.instance if k not in known)
        return f"{where}: unexpected {', '.join(extra)}."
    if exc.validator == "oneOf":
        # Action families: say which actions exist, or, when the action is
        # known, what is wrong inside that one variant. Dumping every variant
        # is not an error message.
        variants = exc.validator_value
        for key in ("action", "format"):
            branches = variants_by(variants, key)
            if not branches:
                continue
            chosen = exc.instance.get(key) if isinstance(exc.instance, dict) else None
            if not isinstance(chosen, str) or chosen not in branches:
                return f"{where}: unknown {key}. Use one of {', '.join(branches)}."
            for error in exc.context:
                if error.schema_path and variants[error.schema_path[0]] is branches[chosen]:
                    return schema_problem(error)
        return f"{where}: must match one of the {len(variants)} accepted shapes."
    if exc.validator == "enum":
        return f"{where}: value is not an allowed option ({len(exc.validator_value)} options). Use tools_options to find a current value."
    return f"{where}: must satisfy {exc.validator} {json.dumps(exc.validator_value)[:300]}."


@server.call_tool(validate_input=False)
async def call_tool(name, arguments):
    try:
        caller = server.request_context.request.scope["mcp_caller"]
        value = await dispatch(caller, name, arguments or {})
        if isinstance(value, list) and value and isinstance(value[0], (TextContent,)):
            return CallToolResult(content=value)
        from mcp.types import ImageContent

        if isinstance(value, list) and value and isinstance(value[0], ImageContent):
            return CallToolResult(content=value)
        payload = value if isinstance(value, dict) else {"items": value}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            structuredContent=payload,
        )
    except McpError as exc:
        result = {"code": exc.code, "message": exc.message}
    except HTTPException as exc:
        # Route details can include internal ids, filenames and submitted values.
        code, message = {
            403: ("forbidden", "This operation is unavailable in the current profile."),
            404: ("not_found", "The requested item is unavailable."),
            409: ("conflict", "The item changed or is busy. Inspect its current state and retry."),
        }.get(exc.status_code, ("operation_failed", "Stimma could not complete this operation.") if exc.status_code >= 500
              else ("invalid_arguments", "Stimma could not apply the request. Check its arguments."))
        result = {"code": code, "message": message}
    except jsonschema.ValidationError as exc:
        # The repr contains the rejected input, including PINs. Never log it.
        result = {
            "code": "invalid_arguments",
            "message": "Arguments do not match the advertised schema. "
            + schema_problem(exc),
        }
    except Exception as exc:
        # Type and location only: exception messages can carry input values.
        # Without this line a failure is undiagnosable from either side.
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        log.warning(
            "MCP tool failed",
            tool=name,
            error=type(exc).__name__,
            location=f"{os.path.basename(frame.filename)}:{frame.lineno}",
        )
        result = {
            "code": "operation_failed",
            "message": "The operation failed. Inspect the workspace and retry only when safe.",
        }
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=json.dumps(result))],
        structuredContent=result,
    )


class Gateway:
    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        parts = request.url.path.split("/")
        try:
            if parts[:3] != ["", "mcp", "profiles"]:
                raise ValueError()
            index = 2
            profile_id = parts[index + 1]
            suffix = parts[index + 2 :]
            origin = request.headers.get("origin")
            if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
                raise McpError("forbidden_origin", "Origin is not allowed.")
            if (
                request.headers.get("x-profile-id")
                or request.query_params.get("profile")
                or request.headers.get("x-profile-pin")
                or request.query_params.get("pin")
            ):
                raise McpError(
                    "conflicting_profile",
                    "Use only the profile bound in the MCP endpoint.",
                )
            if (
                len(suffix) == 2
                and suffix[0] == "download"
                and request.method in ("GET", "HEAD")
            ):
                from .transfers import download

                with ProfileScope(profile_id):
                    response = await download(profile_id, suffix[1])
                    await response(scope, receive, send)
                return
            if len(suffix) == 2 and suffix[0] == "upload" and request.method == "POST":
                from .transfers import upload

                with ProfileScope(profile_id):
                    response = await upload(profile_id, suffix[1], request)
                    await response(scope, receive, send)
                return
            bearer = request.headers.get("authorization", "")
            if not bearer.startswith("Bearer ") or len(bearer) > 256:
                raise McpError(
                    "unauthorized", "Missing or invalid connection key. Create a connection in Stimma under Settings → MCP and send its key as a Bearer token."
                )
            caller = await access.authenticate(profile_id, bearer[7:])
            scope["mcp_caller"] = caller
            from .transfers import request_origin

            request_origin.set(client_origin(request))
            if suffix and suffix != [""]:
                from .transfers import handle

                with ProfileScope(profile_id):
                    response = await handle(caller, suffix, request)
                    await response(scope, receive, send)
                return
            await manager.handle_request(scope, receive, send)
        except (IndexError, ValueError):
            await JSONResponse({"error": "not_found"}, status_code=404)(
                scope, receive, send
            )
        except McpError as exc:
            status = (
                401
                if exc.code == "unauthorized"
                else 404
                if exc.code == "profile_disabled"
                else 403
            )
            await JSONResponse(
                {"error": exc.code, "message": exc.message}, status_code=status
            )(scope, receive, send)


@asynccontextmanager
async def lifespan():
    import asyncio

    # The SDK only supports one run per manager, including on an app restart.
    # Gateway validates Origin before every request, including file transfer.
    global manager
    manager = StreamableHTTPSessionManager(
        server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    async with manager.run():
        watcher = asyncio.create_task(jobs.watch_revocations())
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
    tasks = list(jobs._tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
