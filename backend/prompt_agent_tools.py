"""Tool schemas for the tool screen's assistant (a scoped chat of kind ``tool_screen``).

The screen that owns the chat runs every one of these (``agent_runtime.hosts``,
host "client"): the frontend's command surface (ToolView.vue) must handle each
tool's exact ``name`` with the same handler a click triggers, so the assistant
operates the editor with parity to the user. Model-facing text: descriptions
refer to the editor state the model is given with each message.

Tiers: A–G content edits (undoable), H actions with side effects. Model switch,
presets beyond apply/save and tool hops are not offered.
"""
from typing import Any, Dict, List


def _fn(name: str, description: str, properties: Dict[str, Any], required: List[str] | None = None) -> Dict[str, Any]:
    """Build one OpenAI-format function-tool schema."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
            },
        },
    }


# --- A. Prompt text ---------------------------------------------------------
_PROMPT_TOOLS = [
    _fn(
        "set_prompt",
        "Replace the ENTIRE prompt text. Use for large rewrites, starting over, or ANY structural "
        "change that alters subject count, pronouns, composition, or <angle-bracketed> slot topology "
        "(e.g., turning a solo <person> into <person 1: ...> and <person 2: ...> plus <pose>). "
        "Each <angle-bracketed> slot draws one independent variant per image and supports `label: words` "
        "syntax; never put a plural quantifier like 'two ' in front of a single <person> slot. "
        "Preserve [bracketed] verbatim segments, <angle-bracketed> slots, {a|b|c} lists, saved "
        "wildcards/segments, and '#' comment lines unless asked to change them. "
        "An empty string clears the prompt.",
        {"text": {"type": "string"}},
        ["text"],
    ),
    _fn(
        "edit_prompt",
        "Change part of the prompt by exact string replacement. Use for local wording, color, prop, "
        "or detail tweaks that preserve sentence structure and <angle-bracketed> slot topology (it "
        "applies instantly). Do NOT use edit_prompt for structural changes like changing subject "
        "count or prefixing 'two ' onto a single <person> slot — use set_prompt instead. old_string "
        "is ONLY the words that change, plus just enough neighbors to match once; new_string is what "
        "replaces them. Several separate local changes are several calls in one response. old_string "
        "must match the current prompt exactly (including whitespace). Replaces the first occurrence "
        "unless replace_all is true.",
        {
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean", "description": "Replace all occurrences. Default false."},
        },
        ["old_string", "new_string"],
    ),
    _fn("clear_prompt", "Empty the prompt text.", {}),
]

# --- B. Parameters (fully data-defined) -------------------------------------
_PARAM_TOOLS = [
    _fn(
        "set_parameter",
        "Set any generation parameter that appears in the editor state's parameter_schema. This covers "
        "negative_prompt, width, height, megapixels, aspect_ratio, guidance, cfg, steps, denoise, "
        "sampler, scheduler, and any other parameter the current tool/model exposes. The value must "
        "respect that parameter's type and its range/enum from parameter_schema.",
        {
            "name": {"type": "string", "description": "A key present in the editor state's parameter_schema."},
            "value": {
                "type": "string",
                "description": "The value as a string. Numbers are parsed (e.g. \"2.0\"); for "
                               "enum params pass the exact option text; booleans as \"true\"/\"false\".",
            },
        },
        ["name", "value"],
    ),
    _fn(
        "set_seed",
        "Set the seed to a specific integer. This also turns OFF randomize-seed. To randomize "
        "instead, use set_randomize_seed.",
        {"value": {"type": "integer", "description": "The seed value."}},
        ["value"],
    ),
    _fn(
        "set_randomize_seed",
        "Turn randomize-seed on or off.",
        {"enabled": {"type": "boolean"}},
        ["enabled"],
    ),
    _fn(
        "set_batch_size",
        "Set the PERSISTENT batch size — the new default for how many images one click of Run "
        "queues (same as the Run button's batch dropdown), and it stays that way across runs. Use "
        "this only when the user wants the default to change ('always make 4', 'set batch to 4'). "
        "For a one-off 'generate 4 images', use generate with count=4 instead — do not change this. "
        "1 means a single generation. Each image is queued separately with its own seed, exactly "
        "like pressing Run that many times.",
        {"size": {"type": "integer", "description": "Images per run, 1-8.", "minimum": 1, "maximum": 8}},
        ["size"],
    ),
    _fn(
        "set_resolution",
        "Set the output image size. Resolution is a dedicated control and is NOT a key in "
        "parameter_schema — use THIS tool for anything about image size, aspect ratio, or "
        "megapixels. Provide whatever the user expressed: width+height in pixels, and/or "
        "megapixels, and/or aspect_ratio (e.g. '1:1', '16:9'), and/or image_size. For upscalers "
        "(when the editor state's resolution.mode is 'upscale') use scale_factor (e.g. 2 for 2×) or "
        "target_resolution (short edge in px) instead. The tool's current mode and allowed values "
        "are in the editor state's resolution; your values are converted/snapped to what this tool "
        "actually supports.",
        {
            "width": {"type": "integer"},
            "height": {"type": "integer"},
            "megapixels": {"type": "number"},
            "aspect_ratio": {"type": "string", "description": "e.g. '1:1', '16:9'"},
            "image_size": {"type": "string", "description": "e.g. '1K', '2K' — only tools that use it"},
            "scale_factor": {"type": "number", "description": "Upscalers only: relative scale, e.g. 2 for 2× (range 0.5–4)."},
            "target_resolution": {"type": "integer", "description": "Upscalers only: target short-edge size in px (480–4320)."},
        },
    ),
]

# --- D. Reference images ----------------------------------------------------
_IMAGE_TOOLS = [
    _fn(
        "flip_image",
        "Flip a reference image horizontally or vertically.",
        {"index": {"type": "integer", "description": "0-based image index."},
         "axis": {"type": "string", "enum": ["horizontal", "vertical"]}},
        ["index", "axis"],
    ),
    _fn(
        "rotate_image",
        "Rotate a reference image 90° left or right.",
        {"index": {"type": "integer", "description": "0-based image index."}, "direction": {"type": "string", "enum": ["left", "right"]}},
        ["index", "direction"],
    ),
    _fn(
        "crop_image",
        "Crop a reference image to a normalized rect (fractions 0-1 of the flipped/rotated image), "
        "with optional free rotation of the rect (straighten). "
        "Pass width=1, height=1, x=0, y=0, rotation=0 (or omit everything) to clear the crop.",
        {
            "index": {"type": "integer", "description": "0-based image index."},
            "x": {"type": "number", "description": "Left edge, 0-1."},
            "y": {"type": "number", "description": "Top edge, 0-1."},
            "width": {"type": "number", "description": "Crop width, 0-1."},
            "height": {"type": "number", "description": "Crop height, 0-1."},
            "rotation": {"type": "number", "description": "Rect rotation in clockwise degrees, -45 to 45."},
        },
        ["index"],
    ),
    _fn(
        "reset_image_transforms",
        "Clear flip/rotate/crop/scale/extend/preprocess on one reference image, back to the original.",
        {"index": {"type": "integer", "description": "0-based image index."}},
        ["index"],
    ),
    _fn("remove_image", "Remove one reference image.", {"index": {"type": "integer", "description": "0-based image index."}}, ["index"]),
    _fn("clear_images", "Remove all reference images.", {}),
    _fn(
        "reorder_image",
        "Move a reference image from one position to another.",
        {"from_index": {"type": "integer"}, "to_index": {"type": "integer"}},
        ["from_index", "to_index"],
    ),
    _fn(
        "preprocess_image",
        "Apply (or clear) a ControlNet preprocessor on a reference image. Use 'none' to clear.",
        {
            "index": {"type": "integer"},
            "preprocessor": {
                "type": "string",
                "enum": ["canny", "depth", "lineart", "lineart_realistic", "pose", "pose_hands", "none"],
            },
        },
        ["index", "preprocessor"],
    ),
    _fn(
        "scale_image",
        "Scale a reference image by factor, target megapixels, or manual width/height.",
        {
            "index": {"type": "integer"},
            "mode": {"type": "string", "enum": ["factor", "megapixels", "manual"]},
            "factor": {"type": "number"},
            "megapixels": {"type": "number"},
            "width": {"type": "integer"},
            "height": {"type": "integer"},
        },
        ["index", "mode"],
    ),
    _fn(
        "extend_image",
        "Extend the canvas (outpaint padding) around a reference image. Padding values are percentages.",
        {
            "index": {"type": "integer"},
            "top": {"type": "number"}, "bottom": {"type": "number"},
            "left": {"type": "number"}, "right": {"type": "number"},
            "bg_color": {"type": "string", "description": "hex, e.g. #ffffff"},
        },
        ["index"],
    ),
]

# --- D2. Inpaint mask -------------------------------------------------------
# Only meaningful on inpaint tools — the editor state's mask is present when the
# screen has a mask editor. Segmentation-backed tools run SAM3 on the source
# image; the rest are the mask editor's own operations.
_MASK_TOOLS = [
    _fn(
        "mask_subject",
        "Mask a subject in the inpaint source image by describing it (runs segmentation). "
        "mode 'replace' starts a fresh mask; 'add' unions with the existing one. Set plural=true "
        "for 'the lights' / 'all windows' style requests so every match is masked. "
        "Only available when the editor state's mask exists.",
        {
            "subject": {
                "type": "string",
                "description": "What to find, as 1-4 simple direct visual words the segmenter "
                               "understands: 'hair', 'shoes', 'red car', 'person on left', "
                               "'background'. Not referential phrases like 'the thing she's holding'.",
            },
            "mode": {"type": "string", "enum": ["replace", "add"], "description": "Default replace."},
            "plural": {"type": "boolean", "description": "Mask every match, not just the best one."},
        },
        ["subject"],
    ),
    _fn(
        "unmask_subject",
        "Remove a described subject from the current mask (runs segmentation and subtracts it).",
        {"subject": {"type": "string"}},
        ["subject"],
    ),
    _fn(
        "expand_mask",
        "Grow the current mask outward by a percentage (default: the editor's current setting).",
        {"percent": {"type": "number", "description": "1-100."}},
    ),
    _fn(
        "contract_mask",
        "Shrink the current mask inward by a percentage (default: the editor's current setting).",
        {"percent": {"type": "number", "description": "1-100."}},
    ),
    _fn("invert_mask", "Invert the mask — masked areas become unmasked and vice versa.", {}),
    _fn("clear_mask", "Clear the mask entirely (the source image stays).", {}),
]

# --- E. LoRAs ---------------------------------------------------------------
_LORA_TOOLS = [
    _fn(
        "search_loras",
        "Find available LoRAs by colloquial name or keywords. There may be thousands of LoRAs and "
        "they are NOT all listed in the editor state, so use this to resolve what the user means before "
        "setting weight/enabled. Returns matching { name, path }.",
        {"query": {"type": "string"}},
        ["query"],
    ),
    _fn(
        "set_lora_weight",
        "Set a LoRA's weight, identified by name or path (from search_loras or the editor state's loras). "
        "Adds the LoRA if it is not already applied.",
        {"lora": {"type": "string", "description": "name or path"}, "weight": {"type": "number"}},
        ["lora", "weight"],
    ),
    _fn(
        "set_lora_enabled",
        "Enable or disable a LoRA by name or path. Enabling adds it if not present; disabling keeps "
        "the row but turns it off.",
        {"lora": {"type": "string"}, "enabled": {"type": "boolean"}},
        ["lora", "enabled"],
    ),
]

# --- E2. Post-processing chain ------------------------------------------------
# A linear list of media→media steps that auto-runs after each generation
# ("after you generate, always upscale 2× and fix the face"). Current steps and
# the built-in filter ids are in the editor state's post_processing; steps are
# addressed by id, 1-based position, or name.
_CHAIN_TOOLS = [
    _fn(
        "set_postprocessing_enabled",
        "Turn the post-processing chain on or off (the panel's header toggle). When on, the "
        "enabled steps run automatically after every generation.",
        {"enabled": {"type": "boolean"}},
        ["enabled"],
    ),
    _fn(
        "add_chain_step",
        "Append (or insert) a step in the post-processing chain. kind 'filter' = a built-in "
        "filter from the editor state's post_processing.available_filters; kind 'tool' = an "
        "image-to-image tool resolved by name (e.g. 'upscale', 'face restore'). Steps ship with "
        "sensible defaults — pass settings only for explicit requests.",
        {
            "kind": {"type": "string", "enum": ["tool", "filter"]},
            "ref": {"type": "string", "description": "Filter id, or a tool's name or id."},
            "position": {"type": "integer", "description": "1-based insert position; appends if omitted."},
            "settings": {"type": "object", "description": "Initial setting overrides."},
        },
        ["kind", "ref"],
    ),
    _fn(
        "remove_chain_step",
        "Remove a step from the chain. To keep it but stop it running, use "
        "set_chain_step_enabled instead.",
        {"step": {"type": "string", "description": "Step id, 1-based position, or name."}},
        ["step"],
    ),
    _fn(
        "reorder_chain_step",
        "Move a chain step to a new position.",
        {
            "step": {"type": "string", "description": "Step id, 1-based position, or name."},
            "to_position": {"type": "integer", "description": "1-based target position."},
        },
        ["step", "to_position"],
    ),
    _fn(
        "configure_chain_step",
        "Update a chain step's settings (merged into its current settings). Filter params are in "
        "the editor state's post_processing.available_filters; tool steps accept that tool's schema params.",
        {
            "step": {"type": "string", "description": "Step id, 1-based position, or name."},
            "settings": {"type": "object"},
        },
        ["step", "settings"],
    ),
    _fn(
        "set_chain_step_enabled",
        "Enable or disable one chain step in place (disabled steps are kept and skipped on run).",
        {
            "step": {"type": "string", "description": "Step id, 1-based position, or name."},
            "enabled": {"type": "boolean"},
        },
        ["step", "enabled"],
    ),
]

# --- F. Markers -------------------------------------------------------------
_MARKER_TOOLS = [
    _fn(
        "set_auto_markers",
        "Choose which markers are AUTO-APPLIED to the images this page GENERATES from now on — like "
        "auto-attaching a label/tag to each new generation. This does NOT tag the current settings "
        "or any existing media, and it does NOT generate anything. Declarative: REPLACES the current "
        "auto-marker selection. Match names against the editor state's markers.available; pass [] to stop "
        "auto-marking.",
        {"markers": {"type": "array", "items": {"type": "string"},
                     "description": "marker names to auto-apply to future generations"}},
        ["markers"],
    ),
]

# --- G. Prompting (the prompt menu) and choices -----------------------------
# The person's own controls: how the prompt is read, how much is added, and the ticks
# on a choice's card. No feature name here: the editor state's prompt_options carries the
# names the user sees.
_OPTION_TOOLS = [
    _fn(
        "set_prompting",
        "Set how the prompt is read when generating, like the prompt menu. Pass mode, detail, variety, "
        "or any combination. "
        "mode: 'vary' reads the prompt once and gives each image its own choices (listed in "
        "the editor state's prompt_choices): one independent variant per <angle-bracketed> slot, keeping its "
        "words, and one option from each {a|b} list. 'direct' sends the words as written (<words> as "
        "their words, {a|b} picks one, saved wildcards fill, [brackets] unwrap, # lines drop) with no "
        "chat model; 'raw' sends the text exactly as typed. The editor state's prompt_options.mode_names "
        "gives the name the user sees for each mode. "
        "detail (Increase Detail in the menu): how much is added when the prompt is read: 'off' nothing, "
        "'medium' what this model needs to read them well, 'high' a full, rich prompt that may add "
        "choices of its own. "
        "variety: 0.0 (most grounded/typical) to 1.0 (most varied/adventurous), default 0.55.",
        {
            "mode": {"type": "string", "enum": ["vary", "direct", "raw"]},
            "detail": {"type": "string", "enum": ["off", "medium", "high"]},
            "variety": {
                "type": "number",
                "description": "Variety dial for mode 'vary': 0.0 (grounded) to 1.0 (wild), default 0.55.",
                "minimum": 0.0,
                "maximum": 1.0,
            },
        },
    ),
    _fn(
        "set_choice",
        "Pin or limit one of the prompt's choices (either a {a|b|c} list or an <angle-bracketed> slot), "
        "like ticking options on its card: one value pins it for every image, several limit each image "
        "to those, and [] lets it vary freely again (keeping any active slot filters). choice is an id "
        "or unique label from the editor state's prompt_choices; values come from that choice's options "
        "(for slots, exact option text or an unambiguous substring match). To permanently drop unwanted "
        "slot options, use remove_slot_variant; to change a slot's mode or person filters, use set_slot; "
        "to add an option to a {a|b|c} list, edit the list; to change what a slot is about, edit its "
        "<words>.",
        {
            "choice": {"type": "string", "description": "A choice id or unique label from the editor state's prompt_choices."},
            "values": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Options to hold. Empty []: draw from every option again.",
            },
        },
        ["choice", "values"],
    ),
    _fn(
        "set_slot",
        "Configure an <angle-bracketed> slot from the editor state's prompt_choices (type 'slot'). "
        "Set mode ('one' = Add Detail, keeping the specific thing and varying its details; "
        "'kind' = Add Variety, drawing different members of its kind or broadening specific words like "
        "<woman> to <person>; to keep literal words with no variation, remove the angle brackets with "
        "set_prompt). "
        "For person slots (kind 'person'), filter by gender, age, and/or descent — matching the slot "
        "picker's filters directly without rewriting the prompt. You can pass mode='kind' together "
        "with person filters in one call; the tool refreshes the slot and applies the filters once "
        "ready, or returns the refreshed slot id if it is still loading. Pass [] for gender/descent "
        "or '' / 'any' for age to clear a filter back to Any.",
        {
            "slot": {"type": "string", "description": "A slot id or unique label from the editor state's prompt_choices."},
            "mode": {
                "type": "string",
                "enum": ["one", "kind"],
                "description": "'one' (Add Detail) or 'kind' (Add Variety).",
            },
            "gender": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Person slot only: gender filter values (e.g. ['woman']). Pass [] to clear.",
            },
            "age": {
                "type": "string",
                "description": "Person slot only: age range or preset (e.g. '30-39', '25-34', '65+', '30s', '32', or stage id). Pass '' or 'any' to clear.",
            },
            "descent": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Person slot only: descent regions or heritages (e.g. ['East Asia'], ['Korean', 'Japanese']). Pass [] to clear.",
            },
        },
        ["slot"],
    ),
    _fn(
        "remove_slot_variant",
        "Permanently remove one or more unwanted options from an <angle-bracketed> slot's pool so they "
        "are never drawn or listed again (same as clicking the trash icon on a variant). slot is an id "
        "or label from the editor state's prompt_choices (type 'slot'). Each entry in variants may be exact "
        "option text or an unambiguous substring matching one option in that slot's pool.",
        {
            "slot": {"type": "string", "description": "A slot id or label from the editor state's prompt_choices."},
            "variants": {
                "type": "array",
                "items": {"type": "string"},
                "description": "One or more option texts (exact or unambiguous substring) to permanently remove.",
            },
        },
        ["slot", "variants"],
    ),
]

# --- G2. Per-tool Instructions ----------------------------------------------
# A single per-tool/preset note (Instructions), co-edited by the user and the
# agent. It rides the editor state on every message, so the agent always sees the
# current text and can target surgical edits. Edits mirror the set_prompt /
# edit_prompt pair (whole-blob set + exact search/replace) so notes edit the
# same way the prompt does.
_NOTES_TOOLS = [
    _fn(
        "set_instructions",
        "Replace the ENTIRE Instructions — the user's standing notes for this tool: preferences and "
        "rules that should shape your future edits (e.g. 'prefer portrait framing', 'whenever there's a "
        "dog make it a great pyrenees', 'keep lighting soft'), plus anything the user asks you to "
        "remember or note here. Use for a full rewrite; empty string clears it; prefer "
        "edit_instructions for small changes. Recording a note does not touch the current prompt; if "
        "the user also wants this image changed now, edit the prompt too.",
        {"content": {"type": "string"}},
        ["content"],
    ),
    _fn(
        "edit_instructions",
        "Surgically edit the Instructions by exact string replacement — the right tool for ADDING one "
        "note or rule, including anything the user asks you to 'remember'. old_string must match the "
        "current Instructions exactly (see the editor state's notes); an empty old_string appends. Replaces "
        "the first occurrence unless replace_all is true.",
        {
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean", "description": "Replace all occurrences. Default false."},
        },
        ["old_string", "new_string"],
    ),
]

# --- H. Actions with side effects (Tier 2) ----------------------------------
_ACTION_TOOLS = [
    _fn(
        "generate",
        "Run generation with the current settings (same as clicking Run). Only do this on explicit "
        "user intent, never as a side effect of an edit. Pass count to queue several images for "
        "THIS run only — 'generate 4 images' is count=4. count is a one-off: it does NOT change the "
        "persistent batch size, so the Run button's batch dropdown is left untouched. Only use "
        "set_batch_size when the user wants a new DEFAULT that persists across runs.",
        {"count": {"type": "integer", "description": "Images to queue for this run only, 1-8. "
                                                     "Default 1. Does not change batch size.",
                   "minimum": 1, "maximum": 8},
         "draw_seed": {"type": "integer", "description": "Only when the prompt has choices (the editor state's prompt_choices). "
                                                         "Each image draws its choices fresh unless you pass a draw_seed: "
                                                         "the same draw_seed gives the same choices. It is separate from "
                                                         "the image seed, so a fixed image seed with no draw_seed varies "
                                                         "only the choices, and a draw_seed with a random image seed "
                                                         "keeps the choices and varies the image.",
                       "minimum": 0}},
    ),
    _fn(
        "start_forever_mode",
        "Start generate-forever mode. Only on explicit user intent.",
        {"concurrency": {"type": "integer", "description": "Optional; defaults to the current setting."}},
    ),
    _fn("stop_forever_mode", "Stop generate-forever mode.", {}),
]

# --- Reading the editor -------------------------------------------------------
# Each message carries the editor's state as it was when the user sent it; this
# reads it again mid-task (after the assistant's own changes).
_READ_TOOLS = [
    _fn(
        "read_editor",
        "Read the editor's current state again (the same JSON you're given with each message: prompt, "
        "parameters, images, LoRAs, choices, Instructions). Use it when you need to see the result of "
        "your own changes before going on; it changes nothing.",
        {},
    ),
]

# --- Undo / redo ------------------------------------------------------------
_HISTORY_TOOLS = [
    _fn(
        "undo",
        "Undo the last change on this screen — exactly like clicking the Undo button. Reverts the "
        "most recent edit (prompt, parameters, images, markers).",
        {},
    ),
    _fn(
        "redo",
        "Redo the change that was just undone — exactly like clicking the Redo button.",
        {},
    ),
]


# --- I. Presets -------------------------------------------------------------
_PRESET_TOOLS = [
    _fn(
        "apply_preset",
        "Load a saved preset by name or id. This REPLACES the current settings (prompt, "
        "parameters, images, etc.). Match against the editor state's presets.available. Only on "
        "explicit user request.",
        {"preset": {"type": "string", "description": "preset name or id from the editor state's presets"}},
        ["preset"],
    ),
    _fn(
        "save_preset",
        "Save the current settings as a new preset under the given name.",
        {"name": {"type": "string"}},
        ["name"],
    ),
    _fn(
        "reset_to_defaults",
        "Reset all settings to the tool's defaults. This clears the prompt and discards current "
        "settings. Only on explicit user request.",
        {},
    ),
]


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    *_PROMPT_TOOLS,
    *_PARAM_TOOLS,
    *_IMAGE_TOOLS,
    *_MASK_TOOLS,
    *_LORA_TOOLS,
    *_CHAIN_TOOLS,
    *_MARKER_TOOLS,
    *_OPTION_TOOLS,
    *_NOTES_TOOLS,
    *_ACTION_TOOLS,
    *_HISTORY_TOOLS,
    *_PRESET_TOOLS,
    *_READ_TOOLS,
]

# Tools that only read: they change nothing and may run side by side.
READ_ONLY_TOOLS = frozenset({"search_loras", "read_editor"})

# Strict function-calling endpoints (e.g. vLLM guided decoding) reject enum
# properties that lack a concrete "type". Ensure every enum is typed as string —
# all our enums are string-valued — so the schema validates everywhere.
for _tool in TOOL_SCHEMAS:
    for _prop in _tool["function"]["parameters"]["properties"].values():
        if "enum" in _prop and "type" not in _prop:
            _prop["type"] = "string"

# Set of valid tool names, for validating tool_calls if needed.
TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}
