"""Editable print controls and rendering through the isolated drawing worker."""

from agent.v2.draw_sdk import StimmaDrawAPI, _detect_image_prop_kinds, _looks_like_image_value
from print_replay import PrintReplayUnavailable
from scalable_image_bundle import (
    ScalableSourceMissingInputError, load_print_edits, load_scalable_source,
)
from scalable_image_worker import ScalableImageProgramError, ScalableImageWorkerError

from .access import access, McpError
from .workspace import _public_reason, media_row


def print_help(topic):
    draw = StimmaDrawAPI(None)
    if topic == "fonts":
        return {"fonts": draw.fonts()}
    return {
        "example": {
            "format": "print",
            "program": 'import doodla as dd\n\n@dd.program(size=("4in", "6in"))\ndef poster(p, ink: dd.Color = "#304050"):\n    p.background(ink)',
            "props": {"ink": "#b84a39"},
            "dpi": 150,
        },
        "usage": (
            "Add a request_key and call content_update. Inspect the result with content_get. For changes, "
            "pass source_ref or target_asset_ref with expected_current_revision, and only the props to change. "
            "Give image props as {ref: SIGNED_REF}. A new program starts a fresh drawing. "
            "Use topic fonts to list typefaces, or the name of a drawing operation or family for details."
        ),
        "drawing_api": draw.help(topic),
    }


async def _load(caller, media, session):
    edits = await load_print_edits(session, media.id, caller.profile_id)
    base = edits.print_media_id if edits else media.id
    try:
        loaded = await load_scalable_source(session, base, caller.profile_id)
    except ScalableSourceMissingInputError as exc:
        raise McpError("not_found", "A pinned input for this print is unavailable.") from exc
    return loaded.bundle if loaded else None, bool(edits)


async def describe(caller, media, session):
    bundle, edited = await _load(caller, media, session)
    if not bundle:
        return {}
    props = dict(bundle.get("props") or {})

    def signed(mid):
        return {"ref": access.ref(caller, "media", mid)}

    for name, ids in bundle.get("pinned_media", {}).items():
        props[name] = [signed(mid) for mid in ids] if isinstance(ids, list) else signed(ids)
    return {
        "program": bundle["program_source"], "props": props, "has_editor_edits": edited,
        **{k: bundle[k] for k in (
            "program_name", "props_schema", "seed", "t", "physical", "document_width",
            "document_height", "inch", "default_dpi", "render_sizing", "palettes", "palette",
        ) if k in bundle},
    }


async def pin_props(caller, payload, session):
    if ("program" in payload) == ("source_ref" in payload):
        raise McpError("invalid_arguments", "Supply a new print program or re-render an existing print.")
    for name, value in payload.get("props", {}).items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict):
                if set(item) != {"ref"}:
                    raise McpError("invalid_arguments", f"Use a signed ref for image control {name!r}.")
                media = await media_row(caller, item["ref"], session)
                item["ref"] = access.ref(caller, "media", media.id)


async def render(caller, args, session, sdk, source):
    if source:
        bundle, _ = await _load(caller, source, session)
        if not bundle:
            raise McpError("invalid_arguments", "source_ref must be an editable print.")
        kinds = _detect_image_prop_kinds(bundle["program_source"], bundle.get("program_name"))
    else:
        kinds = _detect_image_prop_kinds(args["program"])

    async def decode(name, item):
        if isinstance(item, dict) and set(item) == {"ref"}:
            media = await media_row(caller, item["ref"], session)
            return {"media_id": media.id}
        # Avoid the SDK's convenience conversion of numeric IDs and workspace paths.
        if name in kinds or _looks_like_image_value(sdk, item):
            raise McpError("invalid_arguments", f"Image control {name!r} needs a signed ref.")
        return item

    props = {}
    for name, value in args.get("props", {}).items():
        if value is None:
            props[name] = None
        elif isinstance(value, list):
            props[name] = [await decode(name, item) for item in value]
        else:
            props[name] = await decode(name, value)
    options = {k: args[k] for k in ("seed", "t", "width", "height", "dpi", "long_edge", "palettes") if k in args}
    try:
        if source:
            result = await sdk.draw.rerender(source.id, props, **options)
        else:
            program = sdk.workspace_dir / "print.py"
            program.write_text(args["program"], encoding="utf-8")
            result = await sdk.draw.render(program.name, props, **options)
    except PrintReplayUnavailable as exc:
        raise McpError("window_required", "Open Stimma to replay this print's image editor adjustments.") from exc
    except ScalableImageProgramError as exc:
        location = f"Line {exc.line}: " if exc.line else ""
        raise McpError("print_program_error", location + _public_reason(exc)) from exc
    except ScalableImageWorkerError as exc:
        raise McpError("render_failed", "The drawing worker could not render this program.") from exc
    except (TypeError, ValueError) as exc:
        raise McpError("invalid_arguments", _public_reason(exc)) from exc
    return result.media_id, {"width": result.width, "height": result.height, "warnings": result.warnings}
