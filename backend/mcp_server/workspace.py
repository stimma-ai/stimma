"""Workspace reads and execution adapters shared by both MCP transports."""

from __future__ import annotations
import base64
import hashlib
import io
import json
from pathlib import Path
from sqlalchemy import select
from database import Asset, AssetRevision, MediaItem
from .access import access, McpError
from .operations import Binding, present
from utils.schema_media import map_media_leaves, media_kinds
from core.logging import get_logger

log = get_logger(__name__)

query_binding = Binding("assets", "browse_assets", "asset")
lineage_binding = Binding("media_files", "get_media_lineage_tree", "media")


async def live_project_id(caller, ref, session):
    from project_service import is_live_project

    if ref is None:
        return None
    project_id = int(access.resolve(caller, ref, "project"))
    if not await is_live_project(session, project_id):
        raise McpError("not_found", "Project is unavailable.")
    return project_id


async def refresh_custom_tools():
    from providers.registry import ProviderRegistry

    registry = ProviderRegistry()
    provider = registry.get_provider("user-tools")
    if provider:
        await registry.refresh_tools("user-tools", force_refresh=True)


async def tool_descriptor(caller, ref):
    from providers.registry import ProviderRegistry

    tool_id = access.resolve(caller, ref, "tool")
    if tool_id.startswith("user-tools:"):
        await refresh_custom_tools()
    await ProviderRegistry().wait_for_discovery()
    value = ProviderRegistry().get_tool(tool_id)
    if not value:
        raise McpError(
            "provider_unavailable",
            "Tool is not currently available. Refresh the catalog.",
        )
    return tool_id, *value


def tool_version(descriptor):
    return hashlib.sha256(
        json.dumps(
            {
                "parameters": descriptor.parameter_schema,
                "output": descriptor.output_schema,
                "tasks": task_types(descriptor),
                "definition": (descriptor.metadata or {}).get("definition_version"),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


def task_types(tool):
    types = getattr(tool, "task_types", None)
    primary = getattr(tool, "task_type", None)
    return list(types) if types else [primary] if primary else []


async def tools_search(caller, query, task_type, offset, session, *, project_ref=None):
    from providers.registry import ProviderRegistry
    from agent.v2.permissions import get_stp_permission_decision

    await ProviderRegistry().wait_for_discovery()
    from database import Chat

    chat = Chat(project_id=await live_project_id(caller, project_ref, session))
    await refresh_custom_tools()
    matches = []
    for tool_id, provider, tool in ProviderRegistry().list_all_tools():
        if query.lower() not in (tool_id + " " + tool.name + " " + (tool.description or "")).lower():
            continue
        if task_type and task_type not in task_types(tool):
            continue
        if await get_stp_permission_decision(tool_id, chat, session) == "deny":
            continue
        matches.append(
            {
                "tool_ref": access.ref(caller, "tool", tool_id),
                "tool_id": tool_id,
                "name": tool.name,
                "description": tool.description,
                "task_types": task_types(tool),
                "provider": provider.provider_name,
                "status": provider.status.value,
            }
        )
    matches.sort(key=lambda item: (item["name"], item["tool_ref"]))
    return {
        "items": matches[offset : offset + 50],
        "total": len(matches),
        "next_offset": offset + 50 if len(matches) > offset + 50 else None,
    }


async def tools_inspect(caller, ref, *, fields=None, refresh=False, include_options=False):
    tool_id, provider, tool = await tool_descriptor(caller, ref)
    if refresh:
        from providers.registry import ProviderRegistry
        await ProviderRegistry().refresh_tools(provider.provider_id, force_refresh=True)
        _, provider, tool = await tool_descriptor(caller, ref)
    schema = tool.parameter_schema
    if fields is not None:
        schema = {**schema, "properties": {k: v for k, v in schema.get("properties", {}).items() if k in fields}, "required": [k for k in schema.get("required", []) if k in fields]}
    if not include_options:
        def compact(node):
            if isinstance(node, list):
                return [compact(v) for v in node]
            if not isinstance(node, dict):
                return node
            result = {k: compact(v) for k, v in node.items()}
            if isinstance(result.get('enum'), list) and len(result['enum']) > 50:
                result['x-enum-count'] = len(result.pop('enum'))
                result['x-options-help'] = 'Use tools_options to search allowed values, or tools_inspect include_options true for the full enum.'
            return result
        schema = compact(schema)
    return {
        "tool_ref": ref,
        "tool_id": tool_id,
        "task_types": task_types(tool),
        "name": tool.name,
        "description": tool.description,
        "schema_version": tool_version(tool),
        "parameter_schema": schema,
        "output_schema": tool.output_schema,
        "status": provider.status.value,
        "media_inputs": "For pickers, file inputs and x-media fields (including keyframes), use an asset, revision or media ref from Stimma. Inputs are pinned when the job is accepted.",
    }


def media_input(prop):
    return any(media_kinds(node) or "x-accept-media" in node or node.get("format") == "file-path"
               for node in (prop, prop.get("items") or {}))


def previous_input(descriptor, field, reference):
    prop = descriptor.parameter_schema.get("properties", {}).get(field, {})
    if not media_input(prop):
        raise McpError("invalid_arguments", "Previous output must bind to a declared media parameter.")
    return [reference] if prop.get("type") == "array" else reference


async def tool_parameters(caller, descriptor, parameters, session, *, pin=False, from_previous=None):
    # Provider schemas retain their own types, so validate what the assistant
    # sent (refs are strings) before media fields are swapped for what the
    # executor wants. Only fields the schema marks as media inputs resolve
    # refs; arbitrary paths or URLs are never accepted.
    import jsonschema

    props = descriptor.parameter_schema.get("properties") or {}
    # The SDK also understands internal arguments and nested call wrappers.
    # Only the advertised provider parameters belong at this boundary.
    if any(key not in props or key.startswith("_") or key == "params_from"
           or (key in ("inputs", "parameters") and isinstance(value, dict))
           for key, value in parameters.items()):
        raise McpError("invalid_arguments", "Use only parameters declared by tools_inspect.")
    check = parameters
    if from_previous:
        if from_previous in parameters:
            raise McpError("invalid_arguments", "Omit the parameter supplied by input_from_previous.")
        check = {**parameters, from_previous: previous_input(descriptor, from_previous, "media:previous")}
    jsonschema.validate(check, descriptor.parameter_schema)

    async def resolve(ref, prop, path):
        media = await media_row(caller, ref, session)
        if pin:
            return access.ref(caller, "media", media.id)
        if media_kinds(prop) or media_kinds(prop.get("items")):
            # Scalar file pickers can require a string. The queue resolves
            # both integer and digit-string library IDs, retaining lineage.
            if len(path) == 1 and prop.get("type") == "string":
                return str(media.id)
            return media.id
        return str(media.file_path)

    result = dict(parameters)
    for name, prop in props.items():
        if result.get(name) is None or not media_input(prop):
            continue
        if prop.get("x-media") is not None or (prop.get("items") or {}).get("x-media") is not None:
            continue
        many = isinstance(result[name], list)
        values = result[name] if many else [result[name]]
        resolved = [await resolve(ref, prop, (name,)) for ref in values]
        result[name] = resolved if many else resolved[0]
    return await map_media_leaves(result, descriptor.parameter_schema, resolve)


async def media_row(caller, reference, session, *, preview_only=False):
    if not isinstance(reference, str):
        raise McpError("invalid_arguments", "Use a signed asset, revision or media reference.")
    kind = reference.split(":", 1)[0]
    ephemeral_run = None
    if kind == "context_media" and preview_only:
        identifier, ephemeral_run = json.loads(
            access.resolve(caller, reference, "context_media")
        )
    elif kind == "asset":
        asset = await session.get(
            Asset, int(access.resolve(caller, reference, "asset"))
        )
        if not asset or asset.deleted_at or asset.state != "active":
            raise McpError("not_found", "Asset is unavailable.")
        revision = await session.get(AssetRevision, asset.current_revision_id)
        if not revision or revision.deleted_at:
            raise McpError("not_found", "Revision is unavailable.")
        identifier = revision.primary_media_id
    elif kind == "revision":
        revision = await session.get(
            AssetRevision, int(access.resolve(caller, reference, "revision"))
        )
        if not revision or revision.deleted_at:
            raise McpError("not_found", "Revision is unavailable.")
        identifier = revision.primary_media_id
    else:
        identifier = int(access.resolve(caller, reference, "media"))
    row = await session.get(MediaItem, identifier)
    if (
        not row
        or row.deleted_at
        or row.deletion_pending_at
        or row.ephemeral_run_id != ephemeral_run
    ):
        raise McpError("not_found", "Media is unavailable.")
    return row


async def preview(caller, reference, session):
    from mcp.types import ImageContent, TextContent
    from utils.query_builder import VIDEO_FORMATS

    row = await media_row(caller, reference, session, preview_only=True)
    path = Path(row.file_path)
    if not path.is_file():
        raise McpError(
            "preview_unavailable",
            "No inline preview for this format; download it with media_export.",
        )
    video = row.file_format.lower() in VIDEO_FORMATS
    if video:
        from fastapi import HTTPException
        from productions.routes import frames_sprite

        try:
            path = Path((await frames_sprite(row.id, count=6, height=96, session=session)).path)
        except HTTPException as exc:
            raise McpError("preview_unavailable", "Could not read video frames. Use media_export for the clip.") from exc
    if video or row.file_format.lower() in ("png", "jpg", "jpeg", "webp", "gif", "bmp"):
        from PIL import Image, ImageOps

        with Image.open(path) as source:
            picture = ImageOps.exif_transpose(source)
            picture.thumbnail((1024, 1024))
            buffer = io.BytesIO()
            picture.convert("RGB").save(buffer, format="JPEG", quality=85)
        return [
            ImageContent(
                type="image",
                data=base64.b64encode(buffer.getvalue()).decode(),
                mimeType="image/jpeg",
            )
        ]
    if row.file_format.lower() in ("stimmaset.json", "stimmagrid.json"):
        from .documents import inspect

        return await inspect(caller, {"ref": reference}, session)
    if row.file_format.lower() in (
        "svg",
        "md",
        "txt",
        "json",
    ):
        if path.stat().st_size > 128 * 1024:
            raise McpError(
                "transfer_required", "This document is too large to show inline; download it with media_export."
            )
        return [TextContent(type="text", text=path.read_text())]
    raise McpError(
        "preview_unavailable",
        "No inline preview for this format; download it with media_export.",
    )


async def assets_get(caller, references, session):
    from routes.assets import get_asset

    return {
        "items": [
            present(
                caller,
                await get_asset(int(access.resolve(caller, ref, "asset")), session),
                "asset",
            )
            for ref in references
        ]
    }


def saved_view(caller, row):
    """Turn the desktop's browse filters into replayable assets_query arguments."""
    view = row.to_dict()
    filters = view.pop("filters")
    args = {"sort_by": view["sort_by"]}
    for name, key in {
        "promptQuery": "prompt_query", "similarToText": "similar_to_text", "isImported": "is_imported",
        "isUnused": "is_unused", "createdAfter": "created_after", "createdBefore": "created_before",
        "showExpiring": "show_expiring", "excludeExpiring": "exclude_expiring",
    }.items():
        if filters.get(name) not in (None, ""):
            args[key] = filters[name]
    for name, key in {
        "mediaTypes": "media_types", "excludedMediaTypes": "excluded_media_types",
        "resolutions": "resolutions", "excludedResolutions": "excluded_resolutions",
        "selectedTools": "tool_ids", "excludedTools": "excluded_tool_ids",
    }.items():
        if filters.get(name):
            args[key] = ",".join(map(str, filters[name]))
    if row.project_id is not None:
        args["project_id"] = row.project_id
    else:
        membership = filters.get("projectMembership")
        if membership in ("any", "none"):
            args["has_project"] = membership == "any"
        # Like SavedViewPage, keep project assets in views that predate this flag.
        if not (filters.get("includeProjects", True) or filters.get("selectedProjects") or membership == "any"):
            args["scope"] = "unfiled"
    for prefix, excluded in (("selected", ""), ("excluded", "excluded_")):
        for group, field in (("Tags", "tag_ids"), ("Markers", "marker_ids"), ("Projects", "project_ids")):
            if group == "Projects" and row.project_id is not None:
                continue
            ids = filters.get(prefix + group)
            if ids:
                args[excluded + field] = ids
        folders = filters.get(prefix + "Folders")
        if folders:
            args[excluded + "source_refs"] = [
                access.ref(caller, "source", hashlib.sha256(path.encode()).hexdigest()) for path in folders
            ]
    if filters.get("madeWith"):
        args["element_ids"] = filters["madeWith"]
    for name, key in (("similarTo", "similar_to"), ("similarFaceTo", "similar_face_to")):
        ids = filters.get(name)
        if ids:
            args[key] = [access.ref(caller, "media", mid) for mid in (ids if isinstance(ids, list) else [ids])]
    return {**view, "filters": args}


async def catalog(caller, kind, offset, session, *, project_ref=None, query=None):
    from database import Marker, Tag, SavedView
    from config import get_settings

    if project_ref is not None and kind not in ("elements", "saved_views", "implicit_markers"):
        raise McpError("invalid_arguments", "Only elements, saved views and implicit markers accept project_ref.")
    if query is not None and kind != "elements":
        raise McpError("invalid_arguments", "Only elements accept a catalog query.")
    project_id = await live_project_id(caller, project_ref, session)
    if kind == "elements":
        from elements.bundle import list_elements

        items = await list_elements(session, query=query, project_id=project_id, limit=offset + 101)
        return {"items": present(caller, items[offset:offset + 100]),
                "next_offset": offset + 100 if len(items) > offset + 100 else None}
    if kind == "implicit_markers":
        from routes.assets import get_available_implicit_markers

        markers = await get_available_implicit_markers(state="active", project_id=project_id, session=session)
        return {"items": present(caller, markers["markers"][offset:], "marker")}

    if kind == "sources":
        profile = get_settings().get_profile(caller.profile_id)
        return {
            "items": [
                {
                    "ref": access.ref(
                        caller,
                        "source",
                        hashlib.sha256(folder.path.encode()).hexdigest(),
                    ),
                    "name": Path(folder.path).name,
                }
                for folder in profile.folders
            ][offset : offset + 100]
        }
    if kind == "skills":
        from routes.settings import list_skills_endpoint

        return {
            "items": present(caller, await list_skills_endpoint())[
                offset : offset + 100
            ]
        }
    if kind == "formats":
        from upload_service import UploadService
        from utils.query_builder import VIDEO_FORMATS
        from productions.switch import productions_enabled

        from .server import content_variants, variants_by

        enabled = await productions_enabled(session)
        return {
            "productions_enabled": enabled,
            "content_update": [
                name for name in variants_by(content_variants, "format") if enabled or name != "video"
            ],
            "upload": sorted(ext.lstrip(".") for ext in UploadService.ALLOWED_EXTENSIONS),
            "download": ["original", "bundle"],
            "preview": [
                "png",
                "jpg",
                "jpeg",
                "webp",
                "gif",
                "svg",
                "md",
                "txt",
                "json",
                "bmp",
                "stimmaset.json",
                "stimmagrid.json",
                *sorted(VIDEO_FORMATS),
            ],
        }
    model = {"markers": Marker, "tags": Tag, "saved_views": SavedView}[kind]
    query = select(model)
    if kind == "saved_views":
        query = query.where(SavedView.deleted_at.is_(None))
        if project_id is not None:
            query = query.where(SavedView.project_id == project_id)
    rows = list((await session.scalars(query.order_by(model.id).offset(offset).limit(100))).all())
    return {
        "items": present(
            caller,
            [saved_view(caller, row) if kind == "saved_views" else row.to_dict() for row in rows],
            {"markers": "marker", "tags": "tag", "saved_views": "view"}[kind],
        ),
        "next_offset": offset + 100 if len(rows) == 100 else None,
    }


def _where(exc):
    import os, traceback

    frames = traceback.extract_tb(exc.__traceback__)
    return f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else "?"


def _public_reason(exc):
    import re

    text = str(exc).strip() or type(exc).__name__
    text = re.sub(r"(?<![\w./-])(?:/[\w.\-]+){2,}", "<path>", text)
    return text[:300]


async def execute_tools(caller, args, session, chat, job):
    from agent.v2.code_runtime import StimmaSDK, ToolResult
    from agent.v2.workspace import get_workspace_dir, get_project_workspace
    from .jobs import check_execution

    sdk = StimmaSDK(
        session=session,
        chat_id=chat.id,
        workspace_dir=get_workspace_dir(chat.id, chat.project_id),
        project_workspace_dir=get_project_workspace(chat.project_id),
        interrupt_checker=check_execution,
        project_id=chat.project_id,
    )
    if args.get("batch") and args.get("chain"):
        raise McpError("invalid_arguments", "Choose a batch or a chain.")
    # How the prompt is read (enhance_prompt, vary, keep_choices, draw_seed) applies to
    # each run of the tool, never to a chain's later steps.
    prompt_handling = {k: args[k] for k in ("enhance_prompt", "vary", "keep_choices", "draw_seed") if k in args}
    steps = [
        {
            "tool_ref": args["tool_ref"],
            "schema_version": args["schema_version"],
            "parameters": p,
            "task_type": args.get("task_type"),
            "prompt_handling": prompt_handling,
        }
        for p in (args.get("batch") or [args["parameters"]])
    ]
    if args.get("chain"):
        steps.extend(args["chain"])
    manifest = {"items": [], **({"retry_of": args["_retry_of"]} if args.get("_retry_of") else {})}
    previous = None
    for index, step in enumerate(steps):
        identity = {
            "index": index,
            "original_index": args.get("_batch_indices", list(range(len(steps))))[index],
            **({"label": args["batch_labels"][index]} if "batch_labels" in args else {}),
        }
        check_execution()
        manifest["active_index"] = index
        job.result_json = json.dumps(manifest)
        await session.commit()
        tool_id, _, descriptor = await tool_descriptor(caller, step["tool_ref"])
        if tool_version(descriptor) != step["schema_version"]:
            raise McpError(
                "schema_changed", "This tool's schema changed. Call tools_inspect again and use the new schema_version."
            )
        raw = dict(step["parameters"])
        if step.get("input_from_previous"):
            if not previous:
                raise McpError(
                    "missing_input", "The previous step did not produce media."
                )
            field = step["input_from_previous"]
            raw[field] = previous_input(descriptor, field, previous)
        previous = None
        parameters = await tool_parameters(caller, descriptor, raw, session)
        parameters.update(step.get("prompt_handling") or {})
        try:
            mode = {"_task_type": step["task_type"]} if step.get("task_type") else {}
            output = await sdk._dispatch_tool(tool_id, _params_dict=parameters, **mode)
            if isinstance(output, ToolResult):
                result = output
                if args.get("target_asset_ref") and index == len(steps) - 1:
                    from .content import save_generated_revision

                    saved = await save_generated_revision(caller, args, session, sdk, result)
                else:
                    saved = await sdk.library.save(output)
                    if saved.get("asset_id"):
                        saved["revision_id"] = await session.scalar(select(AssetRevision.id).where(
                            AssetRevision.primary_media_id == saved["media_id"],
                            AssetRevision.asset_id == saved["asset_id"],
                        ))
                previous = access.ref(caller, "media", saved["media_id"])
                output = present(caller, saved, "asset")
                # What was sent when it differs from what was written, and with vary,
                # what this item drew (copy them into keep_choices / draw_seed).
                if isinstance(output, dict):
                    if result.sent_prompt:
                        output["sent_prompt"] = result.sent_prompt
                    if result.draw_seed is not None:
                        output["choices"] = result.choices or {}
                        output["draw_seed"] = result.draw_seed
            else:
                output = present(caller, output)
            manifest["items"].append(
                {**identity, "state": "succeeded", "output": output}
            )
        except Exception as exc:
            from agent.v2.tool_permission_gate import ToolPermissionDenied

            from agent.v2.tools.call_tool import ToolExecutionFailed
            known = isinstance(exc, (ToolPermissionDenied, ToolExecutionFailed))
            code = "forbidden" if isinstance(exc, ToolPermissionDenied) else "provider_execution_failed" if known else "execution_outcome_unknown"
            log.warning(
                "MCP tools_run item failed",
                tool=tool_id,
                index=index,
                error=type(exc).__name__,
                location=_where(exc),
            )
            manifest["items"].append(
                {
                    **identity,
                    "state": "failed" if known else "interrupted",
                    "error": {
                        "code": code,
                        # The reason, with server paths removed, so the caller
                        # can fix its call instead of guessing. An unknown
                        # outcome still means: do not simply resubmit.
                        "message": _public_reason(exc)
                        + ("" if known else " Check the job's retained results before running this again."),
                    },
                }
            )
            job.result_json = json.dumps(manifest)
            await session.commit()
            if args.get("chain") or not known:
                break
        job.result_json = json.dumps(manifest)
        await session.commit()
    return manifest
