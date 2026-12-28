"""Reusable library Elements, backed by the editor's immutable bundle service."""

import asyncio
from pathlib import Path
import shutil
import tempfile

from sqlalchemy import text

from elements import bundle, manifest

from .access import access, McpError
from .documents import file_source
from .operations import present
from .workspace import _public_reason, media_row


async def describe(caller, media, revision, session):
    from elements.lineage import element_outputs

    detail = await bundle.element_detail(session, revision.asset_id, media_id=media.id)
    detail["outputs"] = await element_outputs(session, revision.asset_id)
    detail["cover_member_key"] = (detail["cover"] or {}).get("key")
    result = present(caller, detail)
    for entry in result["media"]:
        entry["ref"] = entry.get("asset_ref") or entry.get("media_ref")
    return result


async def _assemble(caller, args, session, folder, target, directory):
    if target:
        if target.asset_type != "element":
            raise McpError("invalid_arguments", "The target must be an Element.")
        _, revision, media = await bundle.element_asset(session, target.id)
        await bundle.copy_bundle_to(media, directory)
        data = await bundle.visible_manifest(session, revision.id, manifest.read_manifest(directory))
        data["name"] = args.get("title") or target.title or data["name"]
    else:
        data = manifest.new_manifest(args.get("title"), args.get("kind"), args.get("description"))
    for key in ("kind", "description", "tags", "loras", "cover_member_key"):
        if key in args:
            data[key] = args[key]
    if "media_menu" in args:
        menu = []
        for entry in args["media_menu"]:
            member = dict(entry)
            ref = member.pop("ref")
            media = await media_row(caller, ref, session)
            if media.file_format == "stimmaelement":
                raise McpError("invalid_arguments", "Elements cannot contain other Elements.")
            if ref.startswith("asset:"):
                member["asset_id"] = int(access.resolve(caller, ref, "asset"))
            else:
                member["embedded_media_id"] = media.id
            menu.append(member)
        data["media_menu"] = menu
        if not target and menu and "cover_member_key" not in args:
            data["cover_member_key"] = menu[0]["key"]
    if "instructions" in args or not target:
        instructions = args.get("instructions", manifest.starter_instructions(data["name"], data["kind"], data["description"]))
        (directory / manifest.INSTRUCTIONS_NAME).write_text(instructions, encoding="utf-8")
    for name in args.get("remove_files", []):
        path = directory / manifest.check_file_path(name)
        if path.is_file():
            path.unlink()
    for entry in args.get("files", []):
        path = directory / manifest.check_file_path(entry["name"])
        path.parent.mkdir(parents=True, exist_ok=True)
        source = await file_source(caller, entry, session, folder)
        await asyncio.to_thread(shutil.copyfile, source, path)
    manifest.write_manifest(directory, data)


async def save_element(caller, args, session, chat, folder, target):
    from asset_association_service import attach_asset_to_project
    from .content import revision_target, publish

    try:
        with tempfile.TemporaryDirectory(prefix="mcp-element-") as directory:
            await _assemble(caller, args, session, folder, target, Path(directory))
            # commit_element owns the commit and reuses the editor's member,
            # tile and file validation. Compare again under the write lock.
            await session.commit()
            await session.execute(text("BEGIN IMMEDIATE"))
            if target:
                target = await revision_target(caller, args, session)
                if chat.project_id is not None:
                    await attach_asset_to_project(session, chat.project_id, target.id)
            saved = await bundle.commit_element(
                session, source_dir=Path(directory), profile_id=caller.profile_id,
                project_id=chat.project_id, origin_type="mcp_edit",
                asset_id=target.id if target else None,
                base_revision_id=target.current_revision_id if target else None,
                note=args.get("note"),
            )
    except bundle.ElementConflict as exc:
        raise McpError("revision_conflict", "The Element changed. Inspect its current revision.") from exc
    except (bundle.ElementError, manifest.ElementManifestError) as exc:
        raise McpError("invalid_arguments", _public_reason(exc)) from exc
    refs = await publish(caller, saved.asset.id, saved.revision.id, saved.media.id, chat.project_id, saved.created)
    return {**refs, "warnings": saved.warnings}
