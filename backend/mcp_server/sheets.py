"""Contact sheets with signed media attributes and the viewer's stable review anchors."""

import contact_sheet as sheets

from .access import access, McpError
from .operations import present
from .workspace import _public_reason, media_row


async def prepare(caller, payload, session):
    async def resolve(ref):
        return (await media_row(caller, ref, session)).id

    try:
        normalized = await sheets.normalize_sheet_html(payload.pop("html"), resolve)
    except sheets.SheetError as exc:
        raise McpError("invalid_arguments", _public_reason(exc)) from exc
    payload["_sheet"] = vars(normalized)


async def save_sheet(caller, args, session, chat, target):
    normalized = sheets.NormalizedSheet(**args["_sheet"])
    warnings = list(normalized.warnings)
    if target:
        if target.asset_type != "sheet":
            raise McpError("invalid_arguments", "The target must be a contact sheet.")
        dropped = await sheets.unsent_review_anchors(session, target.id) - set(normalized.components) - {"sheet"}
        if dropped:
            warnings.append("Unsent feedback still refers to removed ids: " + ", ".join(sorted(dropped)[:12]))
    title = args.get("title") or (target.title if target else None) or "Contact sheet"
    media = await sheets.save_sheet_media(
        session, html=normalized.html, meta=sheets.sheet_metadata(title=title, normalized=normalized),
        profile_id=caller.profile_id, chat_id=chat.id, project_id=chat.project_id, source="mcp",
    )
    return media.id, {"warnings": warnings, "components": normalized.components}


async def describe(caller, media, revision, session):
    meta = sheets.parse_sheet_metadata(media.raw_metadata)
    if not meta:
        raise McpError("not_found", "The sheet is unavailable.")
    members = set(meta.get("media") or [])

    async def resolve(ref):
        mid = sheets.media_id_of_ref(ref)
        if mid not in members:
            raise McpError("not_found", "A sheet member is unavailable.")
        return mid

    normalized = await sheets.normalize_sheet_html(
        sheets.read_sheet_html(media), resolve, format_ref=lambda mid: access.ref(caller, "media", mid),
    )
    result = {"title": meta.get("title"), "html": normalized.html, "components": normalized.components}
    if revision:
        review = await sheets.get_review(session, revision.asset_id)
        answers = review.pop("answers")
        for row in [*answers.values(), *review["comments"]]:
            row.pop("id", None)
        result["review"] = present(caller, review)
        # These keys are author-chosen HTML ids, even if they look like API fields.
        result["review"]["answers"] = {key: present(caller, row) for key, row in answers.items()}
    return result
