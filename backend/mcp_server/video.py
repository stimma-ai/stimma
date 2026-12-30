"""Video jobs use the same program worker, timeline, renderer and versioned source as the app."""

from pathlib import Path

from database import Asset, UserPreference
from productions import bundle as B, runner
from productions.switch import productions_enabled

from .access import access, McpError
from .workspace import _public_reason, media_row


async def require_enabled(session):
    if not await productions_enabled(session):
        raise McpError("feature_disabled", "Building videos from clips with a program is off in Settings for this profile.")


def entries(spec):
    return spec["replace"] if isinstance(spec, dict) else spec


async def _load(caller, source, session):
    stored = await B.load_production_source(session, source.id, caller.profile_id)
    asset_id = await B.asset_id_for_media(session, source.id)
    draft = stamp = None
    # A hand edit belongs to the current version. Opening an older cut must
    # reproduce that cut without applying the current video's unsaved edits.
    if asset_id is not None:
        asset = await session.get(Asset, asset_id)
        if asset and not asset.deleted_at and await B.current_media_id(session, asset_id) == source.id:
            row = await session.get(UserPreference, B.draft_key(asset_id))
            if row is not None:
                draft = await B.get_draft(session, asset_id)
                if draft:
                    stamp = (asset_id, row.updated_at)
                    draft = B.prune_draft(stored["edits"], draft)
    return stored, asset_id, draft if B.has_edits(draft) else None, stamp


async def clear_rendered_draft(session, asset_id, stamp):
    """Inside the revision transaction, consume only the draft this render started with."""
    if stamp and stamp[0] == asset_id:
        row = await session.get(UserPreference, B.draft_key(asset_id), populate_existing=True)
        if row is not None and row.updated_at == stamp[1]:
            await B.delete_draft(session, asset_id)


async def _run(program, slots, edits, rules=None):
    try:
        timeline = await runner.run_program(program_source=program, slots=slots, edits=edits, rules=rules)
    except runner.ProductionProgramError as exc:
        if exc.error_type == "WorkerError":
            raise McpError("video_program_error", "The video runner was unable to check the program.") from exc
        location = f"Line {exc.line}: " if exc.line else ""
        raise McpError("video_program_error", location + _public_reason(exc)) from exc
    if not {mid for _, mid in B.used_take_media(timeline)} <= set(B.take_media_ids(slots)):
        raise McpError("invalid_arguments", "A video may only use media from its named takes.")
    return timeline


async def describe(caller, media, session):
    if not await productions_enabled(session):
        return {}
    try:
        stored, _, draft, _ = await _load(caller, media, session)
    except B.ProductionSourceMissing:
        return {}
    if stored.get("plain_clip"):
        return {}
    slots = stored["slots"]
    result = {
        "program": stored["program_source"],
        "slots": {
            name: [
                {**{k: v for k, v in take.items() if k not in ("media_id", "media_hash")},
                 "ref": access.ref(caller, "media", take["media_id"])}
                for take in slot["takes"]
            ] for name, slot in slots.items()
        },
        "edits": stored["edits"],
        "draft": draft,
    }
    try:
        effective = B.merged_edits(stored["edits"], draft)
        timeline = await _run(result["program"], await B.with_hand_clips(session, slots, effective), effective,
                              stored.get("rules"))
        result["timeline"] = runner.summarize_timeline(timeline)
    except McpError as exc:
        # A broken draft must not prevent an assistant from recovering the source.
        result["timeline_error"] = {"code": exc.code, "message": exc.message}
    return result


async def _prepare(caller, args, session):
    from productions.sdk import StimmaVideoAPI

    await require_enabled(session)
    program = args.get("program")
    slots, edits = {}, B.empty_edits()
    base_asset_id = base_media_id = stamp = rules = None
    if args.get("source_ref"):
        source = await media_row(caller, args["source_ref"], session)
        try:
            stored, base_asset_id, draft, stamp = await _load(caller, source, session)
        except B.ProductionSourceMissing:
            raise McpError("invalid_arguments", "source_ref needs a video.") from None
        base_media_id = source.id
        program = program or stored["program_source"]
        slots = stored["slots"]
        rules = stored.get("rules")
        edits = B.merged_edits(stored["edits"], draft)
    if not program:
        raise McpError("invalid_arguments", "Supply a program or an editable video. See content_get video_help.")
    patience = B.Patience()
    for name, spec in args.get("slots", {}).items():
        new = []
        for entry in entries(spec):
            media = await media_row(caller, entry["ref"], session)
            new.append((media, entry.get("label"), entry.get("marks")))
        try:
            slots[name] = await B.add_takes(slots.get(name), new, replace=isinstance(spec, dict), session=session, patience=patience)
        except ValueError as exc:
            raise McpError("invalid_arguments", f"Use a playable clip, still or sound in slot {name!r}.") from exc
    B.drop_stale_take_choices(edits, slots)
    edits = B.merged_edits(edits, args.get("edits"))
    slots = await B.with_hand_clips(session, slots, edits)
    try:
        takes = args.get("edits", {}).get("takes", {})
        StimmaVideoAPI._apply_choose(edits, slots, {k: v for k, v in takes.items() if v is not None})
        StimmaVideoAPI._apply_choose(edits, slots, args.get("choose"))
    except ValueError as exc:
        raise McpError("invalid_arguments", _public_reason(exc)) from exc
    timeline = await _run(program, slots, edits, rules)
    state = dict(slots=slots, edits=edits, base_asset_id=base_asset_id, base_media_id=base_media_id, draft_stamp=stamp)
    return program, state, timeline


async def check(caller, args, session):
    if args["action"] == "video_help":
        from productions.help import video_help
        from productions.program import OVERRIDE_KEYS, SPEED_RANGE

        await require_enabled(session)
        return {
            "program_api": video_help("program"),
            "example": {
                "action": "video_check",
                "program": '@production(width=1280, height=720, fps=24)\ndef build(p):\n    p.shot("opening", "wide")',
                "slots": {"wide": [{"ref": "<uploaded media_ref>", "label": "Opening"}]},
            },
            "save": "Replace action with format video, add request_key and call content_update. Poll jobs_get.",
            "overrides": list(OVERRIDE_KEYS),
            "edit_example": {
                "action": "video_check", "source_ref": "<saved video ref>",
                "edits": {"overrides": {"opening": {"trim_take": "t1", "in_delta": 0.1, "speed": 1.25, "mute": True}}},
            },
            "edit": (
                "Inspect with content_get. Use source_ref to check or copy an editable video. To revise it use "
                "target_asset_ref and expected_current_revision. Omit program to keep it. New takes append unless "
                "wrapped in replace. Pass choose to select takes. edits merges params (knobs), overrides by item id, "
                "takes by slot and main-track order over the current edits including the desktop draft. Null clears an edit. "
                f"Use seconds for trim deltas, trim_take to bind trims to a take, and speed from {SPEED_RANGE[0]} to {SPEED_RANGE[1]}."
            ),
        }
    _, _, timeline = await _prepare(caller, args, session)
    return {"timeline": runner.summarize_timeline(timeline)}


async def render(caller, args, session, sdk):
    from productions.render import ProductionRenderError

    program, state, timeline = await _prepare(caller, args, session)
    try:
        result = await sdk.video._save_prepared(
            program, "video.py", state, timeline, title=args.get("title"), tags=None,
        )
    except B.ProductionMediaMissing as exc:
        raise McpError("not_found", "A take is no longer available. Replace it and try again.") from exc
    except ProductionRenderError as exc:
        raise McpError("render_failed", "Could not render the video. Check the timeline and source clips.") from exc
    return result.media_id, {"timeline": result.summary}, state["draft_stamp"]


async def join(caller, args, session, sdk):
    from utils.query_builder import VIDEO_FORMATS

    segments = []
    for entry in args["segments"]:
        media = await media_row(caller, entry["ref"], session)
        if media.file_format.lower() not in VIDEO_FORMATS:
            raise McpError("invalid_arguments", "Each segment must reference a video clip.")
        segments.append({k: v for k, v in entry.items() if k != "ref"} | {"media_id": media.id})
    try:
        report = await sdk.join_video(segments)
    except ValueError as exc:
        raise McpError("invalid_arguments", _public_reason(exc)) from exc
    return Path(report["out"]), {k: report[k] for k in ("frames", "fps", "companions", "mode")}
