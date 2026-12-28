"""Saved-image transforms and structured-document writes, with revision guards."""

from copy import deepcopy
from pathlib import Path
import json
import uuid
from datetime import datetime
from sqlalchemy import select, text
from database import Asset, AssetRevision, MediaItem, MediaLineage, MediaOwner
from .access import access, McpError
from .workspace import media_row


async def prepare_job(caller, args, session):
    """Capture exact inputs before returning a receipt, leaving the request fingerprint untouched."""
    payload = deepcopy(args)
    kind = payload["format"]

    async def pinned(ref):
        return access.ref(caller, "media", (await media_row(caller, ref, session)).id)

    if "target_asset_ref" in payload:
        access.resolve(caller, payload["target_asset_ref"], "asset")
        if not payload.get("expected_current_revision"):
            raise McpError("invalid_arguments", "Revising an Asset requires expected_current_revision.")
        access.resolve(caller, payload["expected_current_revision"], "revision")
        if kind == "video" or (kind == "print" and "program" not in payload):
            payload.setdefault("source_ref", payload["expected_current_revision"])
    elif "expected_current_revision" in payload:
        raise McpError("invalid_arguments", "Supply target_asset_ref with expected_current_revision.")
    for field in ("source_ref", "tile_ref"):
        if field in payload:
            payload[field] = await pinned(payload[field])
    if "source_refs" in payload:
        payload["source_refs"] = [await pinned(ref) for ref in payload["source_refs"]]
    for entry in payload.get("files", []):
        if "source_ref" in entry:
            entry["source_ref"] = await pinned(entry["source_ref"])
    if kind in ("set", "grid"):
        payload["members"] = [await pinned(ref) for ref in payload["members"]]
    elif kind == "package":
        for member in payload.get("members", []):
            member["ref"] = await pinned(member["ref"])
    elif kind == "sprite":
        from sprite_document import DOCUMENT_REF_FIELDS, ANIMATION_REF_FIELDS

        document = payload["document"]
        for obj, fields in [(document, DOCUMENT_REF_FIELDS)] + [
            (entry, ANIMATION_REF_FIELDS) for entry in document["animations"]
        ]:
            for field in fields:
                if field in obj:
                    obj[field]["ref"] = await pinned(obj[field]["ref"])
    elif kind == "print":
        from .prints import pin_props

        await pin_props(caller, payload, session)
    elif kind == "video":
        from .video import entries, require_enabled

        await require_enabled(session)
        for slot in payload.get("slots", {}).values():
            for entry in entries(slot):
                entry["ref"] = await pinned(entry["ref"])
    elif kind == "join_video":
        for entry in payload["segments"]:
            entry["ref"] = await pinned(entry["ref"])
        payload["source_refs"] = [entry["ref"] for entry in payload["segments"]]
    elif kind == "sheet":
        from .sheets import prepare

        await prepare(caller, payload, session)
    elif kind == "element":
        for entry in payload.get("media_menu", []):
            if entry["ref"].startswith("asset:"):
                await media_row(caller, entry["ref"], session)
            else:
                entry["ref"] = await pinned(entry["ref"])
    return payload


async def revision_target(caller, args, session):
    asset_id = int(access.resolve(caller, args["target_asset_ref"], "asset"))
    expected = int(access.resolve(caller, args["expected_current_revision"], "revision"))
    asset = await session.get(Asset, asset_id, populate_existing=True)
    if not asset or asset.deleted_at or asset.state != "active" or asset.current_revision_id != expected:
        raise McpError("revision_conflict", "The Asset changed. Inspect its current revision before retrying.")
    return asset


async def save_generated_revision(caller, args, session, sdk, result):
    """Save the final tool result once, preserving it if the target moved during generation."""
    from asset_association_service import attach_asset_to_project
    from asset_service import create_asset_from_media, infer_asset_type, commit_revision

    saved = await sdk.library._save_payload(result, materialize_asset=False)
    await session.commit()
    await session.execute(text("BEGIN IMMEDIATE"))
    media = await session.get(MediaItem, saved["media_id"])
    target = await session.get(Asset, int(access.resolve(caller, args["target_asset_ref"], "asset")), populate_existing=True)
    expected = int(access.resolve(caller, args["expected_current_revision"], "revision"))
    # Tool View retains a result even if it can no longer advance its input.
    create = (not target or target.deleted_at is not None or target.state != "active"
              or target.current_revision_id != expected or target.asset_type != infer_asset_type(media))
    if create:
        target = await create_asset_from_media(session, media_id=media.id, origin_type="generation_job")
        revision = await session.get(AssetRevision, target.current_revision_id)
        saved["warning"] = "The target changed or has a different type. The result was saved as a new asset."
    else:
        revision = await commit_revision(session, asset_id=target.id, media_id=media.id,
                                         parent_revision_id=expected, note=args.get("note"))
    if sdk.project_id is not None:
        await attach_asset_to_project(session, sdk.project_id, target.id)
    await session.commit()
    await publish(caller, target.id, revision.id, media.id, sdk.project_id, create)
    return {**saved, "asset_id": target.id, "revision_id": revision.id}


async def update(caller, args, session, chat):
    from agent.v2.workspace import get_workspace_dir
    from agent.v2.tools.library import save_workspace_file
    from asset_service import commit_revision, create_asset_from_media, infer_asset_type

    if args['format'] == 'restore':
        return await restore(caller, args, session, chat.project_id)
    target = await revision_target(caller, args, session) if args.get("target_asset_ref") else None
    folder = get_workspace_dir(chat.id, chat.project_id)
    folder.mkdir(parents=True, exist_ok=True)
    built_media = None
    video_draft = None
    details = {}
    source = None
    if args.get("source_ref"):
        source = await media_row(caller, args["source_ref"], session)
    passthrough = args["format"] == "file" or (args["format"] == "image" and not args["transforms"])
    if args["format"] == "element":
        from .elements import save_element

        return await save_element(caller, args, session, chat, folder, target)
    if args["format"] == "print":
        from .documents import sdk_for
        from .prints import render

        built_media, details = await render(caller, args, session, sdk_for(session, chat, folder), source)
    elif args["format"] == "sheet":
        from .sheets import save_sheet

        built_media, details = await save_sheet(caller, args, session, chat, target)
    elif args["format"] in ("video", "join_video"):
        from .documents import sdk_for
        from .video import render, join

        sdk = sdk_for(session, chat, folder)
        if args["format"] == "video":
            built_media, details, video_draft = await render(caller, args, session, sdk)
        else:
            path, details = await join(caller, args, session, sdk)
    elif args['format'] in ('set', 'grid', 'package', 'sprite', 'export'):
        from .documents import build
        try:
            built_media, path = await build(caller, args, session, chat, folder)
        except (ValueError, KeyError) as exc:
            from .workspace import _public_reason
            raise McpError('invalid_arguments', _public_reason(exc)) from exc
    elif passthrough:
        if source is None or not Path(source.file_path).is_file():
            raise McpError("invalid_arguments", "Saving a file requires a reference to an available media file.")
    elif args["format"] == "image":
        if source is None:
            raise McpError(
                "invalid_arguments",
                "Image transformations require an exact source reference.",
            )
        from PIL import Image, ImageOps

        with Image.open(source.file_path) as raw:
            image = ImageOps.exif_transpose(raw).copy()
        for operation in args["transforms"]:
            action = operation["action"]
            if action == "resize":
                image = image.resize(
                    (operation["width"], operation["height"]), Image.Resampling.LANCZOS
                )
            elif action == "crop":
                box = operation["box"]
                if not (
                    0 <= box[0] < box[2] <= image.width
                    and 0 <= box[1] < box[3] <= image.height
                ):
                    raise McpError(
                        "invalid_arguments",
                        "Crop coordinates must lie inside the image.",
                    )
                image = image.crop(box)
            elif action == "rotate":
                image = image.rotate(operation["degrees"], expand=True)
            elif action == "flip_horizontal":
                image = ImageOps.mirror(image)
            elif action == "flip_vertical":
                image = ImageOps.flip(image)
        path = folder / (uuid.uuid4().hex + ".png")
        from utils.image_ops import png_compatible
        png_compatible(image).save(path)
    else:
        extension = {"svg": "svg", "markdown": "md", "layout": "stimmalayout"}[
            args["format"]
        ]
        path = folder / (uuid.uuid4().hex + "." + extension)
        if args["format"] == "layout":
            path.mkdir()
            if source is not None:
                import shutil
                if source.file_format != 'stimmalayout':
                    raise McpError('invalid_arguments', 'Layout source_ref must be a layout.')
                shutil.copytree(source.file_path, path, dirs_exist_ok=True)
            from .documents import safe_name, file_source
            import shutil
            for name in args.get('remove_files', []):
                target = path / safe_name(name)
                if target.is_file():
                    target.unlink()
            for entry in args["files"]:
                destination = path / safe_name(entry['name'])
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(await file_source(caller, entry, session, folder), destination)
            if not (path / "index.html").is_file():
                raise McpError("invalid_arguments", "A layout requires index.html.")
        else:
            content = args["text"]
            if args["format"] == "svg":
                from utils.svg_doc import prepare_text

                content, _ = prepare_text(content)
            path.write_text(content)
    # The assistant's own account of the change is the record: it heads the
    # lineage entry (as the prompt) and labels the version.
    note = (args.get("note") or "").strip()
    sources = [await media_row(caller, ref, session) for ref in args.get("source_refs", [])]
    source_ids = list(dict.fromkeys(
        [row.id for row in sources] if "source_refs" in args else [source.id] if source else []
    ))
    provenance = {
        "task_type": "edit",
        "tool_id": "stimma:assistant-edit",
        "prompt": note,
        "parameters": {
            "format": args["format"],
            **({"note": note} if note else {}),
            **({"transforms": args["transforms"]} if args["format"] == "image" else {}),
        },
        "source_media_ids": source_ids,
    }
    if built_media is not None:
        result = {"media_id": built_media}
    elif not passthrough:
        saved = await save_workspace_file(
            session, str(path), folder, None, provenance=provenance,
            project_id=chat.project_id, metadata_source="mcp", materialize_asset=False,
        )
        if saved.startswith("Error:"):
            raise McpError("save_failed", "Could not save the edited document.")
        result = json.loads(saved)
    if args['format'] == 'export':
        from asset_service import acquire_media_owner
        from .transfers import offer
        await acquire_media_owner(session, media_id=result['media_id'], root_kind='chat',
                                  root_id=chat.id, role='result')
        await session.commit()
        ref = access.ref(caller, 'media', result['media_id'])
        return {'media_ref': ref, **await offer(caller, ref, session)}
    # The shared save helper finishes ingestion first. Lock and compare the
    # current revision in the transaction that acquires the new saved revision.
    await session.commit()
    await session.execute(text("BEGIN IMMEDIATE"))
    if passthrough:
        # New immutable provenance identity over the same stored bytes, as in
        # revision restoration. Do not decode images or discard AV metadata.
        from generation_metadata import build_parameters, dump_generation_metadata
        from utils.lineage import propagate_tool_lineage

        excluded = {"id", "indexed_date", "deleted_at", "deletion_pending_at", "ephemeral_run_id", "random_sort_value", "auto_delete_at"}
        media = MediaItem(**{
            column.name: getattr(source, column.name)
            for column in MediaItem.__table__.columns if column.name not in excluded
        })
        media.tool_id = provenance["tool_id"]
        media.extracted_prompt = note
        media.generation_metadata = dump_generation_metadata(
            task_type="edit", source="mcp", tool_id=media.tool_id, prompt=note,
            parameters=build_parameters(provenance["parameters"]),
            source_inputs=[{"media_id": mid, "role": "source"} for mid in source_ids],
        )
        session.add(media)
        await session.flush()
        for index, mid in enumerate(source_ids):
            session.add(MediaLineage(media_id=media.id, source_media_id=mid, source_order=index, task_type="edit", relationship_type="derived"))
        await propagate_tool_lineage(session, media.id, source_ids, own_tool_id=media.tool_id)
        result = {"media_id": media.id}
    from container_service import CONTAINER_TYPES, infer_structured_member_specs, populate_container_revision_members
    created_media = await session.get(MediaItem, result['media_id'])
    is_container = infer_asset_type(created_media) in CONTAINER_TYPES
    if args.get("target_asset_ref"):
        asset = await revision_target(caller, args, session)
        if asset.asset_type != infer_asset_type(created_media):
            raise McpError("invalid_arguments", "A revision must retain the Asset type; create a new Asset for a different type.")
        revision = await commit_revision(
            session,
            asset_id=asset.id,
            media_id=result["media_id"],
            parent_revision_id=asset.current_revision_id,
            note=note or "Edited by a connected assistant",
        )
        if video_draft is not None:
            from .video import clear_rendered_draft

            await clear_rendered_draft(session, asset.id, video_draft)
    else:
        asset = await create_asset_from_media(
            session, media_id=result["media_id"], title=args.get("title") or (json.loads(created_media.raw_metadata or "{}").get("title") if is_container else None), origin_type="mcp_edit"
        )
        revision = await session.get(AssetRevision, asset.current_revision_id)
        revision.note = note or "Saved by a connected assistant"
    if is_container:
        await populate_container_revision_members(session, container_asset_id=asset.id,
            revision_id=revision.id, members=await infer_structured_member_specs(session, container_media=created_media))
    if 'title' in args:
        asset.title = args['title']
    if chat.project_id is not None:
        from asset_association_service import attach_asset_to_project

        await attach_asset_to_project(session, chat.project_id, asset.id)
    if source:
        # A successfully saved revision now retains the bytes. Release only
        # provisional upload ownership, never an existing library Asset.
        for owner in await session.scalars(select(MediaOwner).where(
            MediaOwner.media_id == source.id, MediaOwner.root_kind == "upload",
            MediaOwner.role == "provisional", MediaOwner.deleted_at.is_(None),
        )):
            owner.deleted_at = datetime.utcnow()
    await session.commit()
    refs = await publish(caller, asset.id, revision.id, result["media_id"], chat.project_id, not args.get("target_asset_ref"))
    return {**refs, **details}


async def publish(caller, asset_id, revision_id, media_id, project_id, created):
    from utils.websocket import ws_manager

    await ws_manager.broadcast(
        "asset_created" if created else "asset_current_revision_changed",
        {"asset_id": asset_id, "revision_id": revision_id, "media_id": media_id},
    )
    if project_id is not None:
        from project_service import broadcast_project_assets_changed

        await broadcast_project_assets_changed(
            project_id, asset_ids=[asset_id], media_ids=[media_id], action="added",
        )
    return {
        "asset_ref": access.ref(caller, "asset", asset_id),
        "revision_ref": access.ref(caller, "revision", revision_id),
        "media_ref": access.ref(caller, "media", media_id),
    }


async def restore(caller, args, session, project_id):
    from asset_service import restore_revision_as_latest
    source_id = int(access.resolve(caller, args['revision_ref'], 'revision'))
    await session.commit()
    await session.execute(text('BEGIN IMMEDIATE'))
    asset = await revision_target(caller, args, session)
    asset_id = asset.id
    source = await session.get(AssetRevision, source_id)
    if not source or source.deleted_at or source.asset_id != asset_id:
        raise McpError('invalid_arguments', 'The revision must belong to this Asset.')
    revision = await restore_revision_as_latest(session, asset_id=asset_id, revision_id=source_id)
    if project_id is not None:
        from asset_association_service import attach_asset_to_project

        await attach_asset_to_project(session, project_id, asset_id)
    await session.commit()
    return await publish(caller, asset_id, revision.id, revision.primary_media_id, project_id, False)
