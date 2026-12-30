"""Search, retrieve, save, and browse the media library."""

import asyncio
import hashlib
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_, delete, func, Integer, literal, update

from ..tools_registry import tool, ToolParameter
from ..library_query import TEXT_FIELDS, METADATA_FACETS, normalize_match, field_match, metadata_values, text_match

from collection_service import serialize_collection
import app_dirs
from core.logging import get_logger
from utils.workspace_copy import copy_workspace_file
from core.profile_context import get_current_profile
from project_service import infer_project_id_from_workspace_path
from providers.registry import ProviderRegistry
from database import (
    Asset, AssetMarker, AssetRevision, AssetTag, CollectionAssetItem, ProjectAsset,
    MediaItem, MediaLineage, MediaSpeech, Tag,
    Collection, CollectionItem, CollectionSection, Marker,
    MediaToolLineage, Face, Project,
)
from generation_metadata import build_parameters, dump_generation_metadata

log = get_logger(__name__)

STATIC_MEDIA_TYPES = ["images", "videos", "audio", "text", "sets", "grids", "sprites", "packages", "structured"]
STATIC_RESOLUTIONS = ["small", "medium", "large", "huge"]
STATIC_SORTS = ["created_desc", "created_asc", "indexed_desc", "indexed_asc", "random"]
OPTION_FACETS = ["media_types", "resolutions", "generated", "folders", "tags", "markers", "tools"]
OPTION_FACETS += sorted(METADATA_FACETS)
FACET_TO_FILTER_KEY = {
    "media_types": "media_types",
    "resolutions": "resolutions",
    "generated": "generated",
    "folders": "folders",
    "tags": "tags",
    "markers": "markers",
    "tools": "tools",
}
FACET_TO_FILTER_KEY.update({name: name for name in METADATA_FACETS})


def _get_default_folder(workspace_dir: Optional[Path] = None) -> str:
    """Get private managed staging for generated library payloads."""
    profile_id = get_current_profile()
    folder = app_dirs.get_managed_staging_dir(profile_id, "generated")
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


def _media_summary(item: MediaItem, asset_id: int | None = None) -> Dict[str, Any]:
    """Compact summary of a media item for search/browse results."""
    gen = _parse_generation_metadata(item) or {}
    params = gen.get("parameters") if isinstance(gen.get("parameters"), dict) else {}
    loras = []
    for values in (params.get("loras"), gen.get("loras")):
        if isinstance(values, list):
            for value in values:
                entries = [{"path": value, "weight": None}] if isinstance(value, str) else _normalize_loras_for_input([value])
                for entry in entries:
                    if entry not in loras:
                        loras.append(entry)
    return {
        "asset_id": asset_id,
        "media_id": item.id,
        "filename": os.path.basename(item.file_path) if item.file_path else None,
        "prompt": _best_prompt(item, gen),
        **_written_prompt(item, gen),
        "width": item.width,
        "height": item.height,
        "tool_id": item.tool_id or gen.get("tool_id"),
        "created_at": item.created_date.isoformat() if item.created_date else None,
        "file_format": item.file_format,
        "model": gen.get("model") or params.get("model") or params.get("checkpoint") or params.get("ckpt_name"),
        "loras": loras,
        "task_type": gen.get("task_type"),
        "metadata_status": item.metadata_status,
        "file_unavailable": bool(item.file_unavailable),
    }


async def _asset_ids_for_media(
    session: AsyncSession, media_ids: list[int]
) -> dict[int, int]:
    if not media_ids:
        return {}
    rows = (
        await session.execute(
            select(AssetRevision.primary_media_id, Asset.id)
            .join(Asset, Asset.current_revision_id == AssetRevision.id)
            .where(
                AssetRevision.primary_media_id.in_(media_ids),
                Asset.state == "active",
                Asset.deleted_at.is_(None),
            )
        )
    ).all()
    return {media_id: asset_id for media_id, asset_id in rows}


def _safe_parse_json(value: Any) -> Any:
    """Accept native objects or JSON strings from the model."""
    if value is None or isinstance(value, (dict, list, bool, int, float)):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return value
    return value


def _normalize_list(value: Any) -> List[Any]:
    """Coerce a scalar/array into a list, preserving order and removing empties."""
    value = _safe_parse_json(value)
    if value is None:
        return []
    if isinstance(value, list):
        return [item for item in value if item not in (None, "")]
    return [value]


def _as_csv(values: List[Any]) -> Optional[str]:
    cleaned = [str(v).strip() for v in values if str(v).strip()]
    return ",".join(cleaned) if cleaned else None


def _validate_media_ids(values):
    if not isinstance(values, list) or not values or len(values) > 500 or any(
        type(value) is not int or value < 1 for value in values
    ):
        raise ValueError("media_ids must be a nonempty list of up to 500 positive integers")
    return list(dict.fromkeys(values))


def _validate_page(limit, offset):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be an integer from 1 to 500")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a nonnegative integer")


def _normalize_filters(filters: Any) -> Dict[str, Any]:
    """Normalize browse filters into a predictable dict shape."""
    parsed = _safe_parse_json(filters)
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError("filters must be an object")

    normalized: Dict[str, Any] = {}
    allowed = TEXT_FIELDS | {"generated", "media_types", "resolutions", "folders", "tags", "markers", "tools", "created_at", "media_ids"}
    unknown = set(parsed) - allowed
    if unknown:
        raise ValueError(f"Unknown library filters: {sorted(unknown)}. Use browse_schema to discover supported fields.")
    for text_key in TEXT_FIELDS & parsed.keys():
        normalized[text_key] = normalize_match(parsed[text_key], text_key)

    if "media_ids" in parsed:
        normalized["media_ids"] = _validate_media_ids(parsed["media_ids"])

    generated = parsed.get("generated")
    if "generated" in parsed and not isinstance(generated, bool):
        raise ValueError("generated must be a boolean")
    if isinstance(generated, bool):
        normalized["generated"] = generated

    for facet in ("media_types", "resolutions", "folders", "tags", "markers", "tools"):
        raw = parsed.get(facet)
        if raw is None:
            continue
        if isinstance(raw, dict):
            if set(raw) - {"include", "exclude"}:
                raise ValueError(f"{facet} accepts only include/exclude; use browse_options for exact values")
            include = _normalize_list(raw.get("include"))
            exclude = _normalize_list(raw.get("exclude"))
        else:
            include = _normalize_list(raw)
            exclude = []
        for value in include + exclude:
            if isinstance(value, bool) or not isinstance(value, (str, int)) or (isinstance(value, str) and not value.strip()):
                raise ValueError(f"{facet}: include/exclude values must be names or IDs")
            if isinstance(value, int) and facet not in {"tags", "markers"}:
                raise ValueError(f"{facet}: values must be strings")
        choices = {"media_types": STATIC_MEDIA_TYPES, "resolutions": STATIC_RESOLUTIONS}.get(facet)
        if choices and set(include + exclude) - set(choices):
            raise ValueError(f"{facet}: use values from {choices}")
        facet_value: Dict[str, List[Any]] = {}
        if include:
            facet_value["include"] = include
        if exclude:
            facet_value["exclude"] = exclude
        if facet_value:
            normalized[facet] = facet_value

    created_at = parsed.get("created_at")
    if "created_at" in parsed and (not isinstance(created_at, dict) or set(created_at) - {"after", "before"}):
        raise ValueError("created_at accepts after/before ISO datetimes")
    if isinstance(created_at, dict):
        if not created_at or any(not isinstance(v, str) or not v.strip() for v in created_at.values()):
            raise ValueError("created_at requires nonempty ISO datetime strings")
        after = created_at.get("after")
        before = created_at.get("before")
        created_filter = {}
        if isinstance(after, str) and after.strip():
            created_filter["after"] = after.strip()
        if isinstance(before, str) and before.strip():
            created_filter["before"] = before.strip()
        if created_filter:
            for date_value in created_filter.values():
                datetime.fromisoformat(date_value)
            normalized["created_at"] = created_filter

    return normalized


def _sort_spec(sort_by: Optional[str], random_seed: Optional[int]) -> Dict[str, Any]:
    effective = (sort_by or "created_desc").strip().lower()
    if effective not in STATIC_SORTS:
        raise ValueError(f"sort_by must be one of {STATIC_SORTS}")
    spec: Dict[str, Any] = {"by": effective}
    if effective == "random":
        spec["random_seed"] = random_seed if random_seed is not None else 42
    return spec


def _copy_filters_without_facet(filters: Dict[str, Any], facet: str) -> Dict[str, Any]:
    copied = json.loads(json.dumps(filters))
    filter_key = FACET_TO_FILTER_KEY.get(facet)
    if filter_key:
        copied.pop(filter_key, None)
    return copied


def _apply_created_at_filters(stmt, created_at: Optional[Dict[str, str]]):
    if not created_at:
        return stmt

    after = created_at.get("after")
    if after:
        try:
            stmt = stmt.where(MediaItem.created_date >= datetime.fromisoformat(after))
        except ValueError:
            pass

    before = created_at.get("before")
    if before:
        try:
            stmt = stmt.where(MediaItem.created_date <= datetime.fromisoformat(before))
        except ValueError:
            pass

    return stmt


async def _resolve_filter_tag_ids(session: AsyncSession, raw_tags: List[Any]) -> List[int]:
    ids: List[int] = []
    names: List[str] = []
    for value in raw_tags:
        if isinstance(value, int):
            ids.append(value)
        elif isinstance(value, str) and value.strip():
            stripped = value.strip()
            if stripped.isdigit():
                ids.append(int(stripped))
            else:
                names.append(stripped)

    if names:
        ids.extend(await _resolve_tag_ids(session, names))

    return list(dict.fromkeys(ids))


async def _resolve_filter_marker_ids(session: AsyncSession, raw_markers: List[Any]) -> List[int]:
    ids: List[int] = []
    names: List[str] = []
    for value in raw_markers:
        if isinstance(value, int):
            ids.append(value)
        elif isinstance(value, str) and value.strip():
            stripped = value.strip()
            if stripped.isdigit():
                ids.append(int(stripped))
            else:
                names.append(stripped)

    if names:
        result = await session.execute(
            select(Marker.id).where(Marker.name.in_(names))
        )
        ids.extend(row[0] for row in result.fetchall())

    return list(dict.fromkeys(ids))


async def chat_media_ids(session: AsyncSession, chat_id: int) -> list[int]:
    """Every media payload this chat produced, displayed or was given.

    The same edges chat deletion treats as the chat's media (generation jobs
    run for it, ownership edges it holds, payloads linked to its rows), plus
    the media its display and attachment rows point at.
    """
    from database import ChatItem, GenerationJob, MediaOwner

    ids: set[int] = set(await session.scalars(
        select(GenerationJob.result_media_id).where(
            GenerationJob.output_context_kind == "chat",
            GenerationJob.output_context_id == str(chat_id),
            GenerationJob.result_media_id.is_not(None),
        )
    ))
    # Promotion to an Asset retires the chat's edge; it still came from here.
    ids.update(await session.scalars(
        select(MediaOwner.media_id).where(
            MediaOwner.root_kind == "chat",
            MediaOwner.root_id == str(chat_id),
        )
    ))
    ids.update(await session.scalars(
        select(MediaItem.id).join(ChatItem, MediaItem.chat_item_id == ChatItem.id)
        .where(ChatItem.chat_id == chat_id)
    ))
    rows = await session.execute(
        select(ChatItem.media_id, ChatItem.media_ids, ChatItem.item_metadata).where(
            ChatItem.chat_id == chat_id,
            or_(ChatItem.media_id.is_not(None), ChatItem.media_ids.is_not(None),
                ChatItem.item_type == "user_message"),
        )
    )
    for row_media_id, row_media_ids, metadata in rows.all():
        if row_media_id is not None:
            ids.add(row_media_id)
        for raw, key in ((row_media_ids, None), (metadata, "workspace_files")):
            if not raw:
                continue
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                continue
            if key is not None:
                parsed = [f.get("media_id") for f in (parsed or {}).get(key) or [] if isinstance(f, dict)] \
                    if isinstance(parsed, dict) else []
            if isinstance(parsed, list):
                ids.update(int(v) for v in parsed if isinstance(v, int) or (isinstance(v, str) and v.isdigit()))
    return sorted(ids)


async def _build_browse_query(
    session: AsyncSession,
    filters: Dict[str, Any],
    sort_by: str,
    random_seed: Optional[int],
    scope: str = "assets",
    project_id: Optional[int] = None,
    chat_id: Optional[int] = None,
):
    from utils.query_builder import build_filtered_query

    if scope not in {"assets", "media", "chat"}:
        raise ValueError("scope must be assets (current library items), media (all retained payloads) or chat (media from this chat)")
    if scope == "chat" and chat_id is None:
        raise ValueError("scope='chat' is only available inside a chat")
    stmt = select(MediaItem).where(
        MediaItem.deleted_at.is_(None),
        MediaItem.deletion_pending_at.is_(None),
        MediaItem.ephemeral_run_id.is_(None),
    )
    if scope == "assets":
        stmt = (
            stmt.join(AssetRevision, AssetRevision.primary_media_id == MediaItem.id)
            .join(Asset, Asset.current_revision_id == AssetRevision.id)
            .where(
                Asset.state == "active",
                Asset.deleted_at.is_(None),
                AssetRevision.deleted_at.is_(None),
                or_(Asset.expires_at.is_(None), Asset.expires_at > datetime.utcnow()),
            )
        )
        if project_id is not None:
            stmt = stmt.join(ProjectAsset, (ProjectAsset.asset_id == Asset.id) & ProjectAsset.deleted_at.is_(None)).where(ProjectAsset.project_id == project_id)
    else:
        # Metadata searches can find intermediates and historical revisions.
        # Organizational facets describe Assets, so require the Assets scope.
        if set(filters) & {"tags", "markers"}:
            raise ValueError("tags/markers require scope='assets'; use media_ids or lineage for retained payloads")
        if scope == "chat":
            stmt = stmt.where(MediaItem.id.in_(await chat_media_ids(session, chat_id)))

    for key in TEXT_FIELDS & filters.keys():
        stmt = stmt.where(field_match(key, filters[key]))
    if "media_ids" in filters:
        stmt = stmt.where(MediaItem.id.in_(filters["media_ids"]))

    tag_include = await _resolve_filter_tag_ids(session, filters.get("tags", {}).get("include", []))
    tag_exclude = await _resolve_filter_tag_ids(session, filters.get("tags", {}).get("exclude", []))
    marker_include = await _resolve_filter_marker_ids(session, filters.get("markers", {}).get("include", []))
    marker_exclude = await _resolve_filter_marker_ids(session, filters.get("markers", {}).get("exclude", []))
    # An unknown include must not broaden a query to the entire library.
    if filters.get("tags", {}).get("include") and not tag_include:
        stmt = stmt.where(False)
    if filters.get("markers", {}).get("include") and not marker_include:
        stmt = stmt.where(False)

    stmt = build_filtered_query(
        stmt,
        media_types=_as_csv(filters.get("media_types", {}).get("include", [])),
        excluded_media_types=_as_csv(filters.get("media_types", {}).get("exclude", [])),
        resolutions=_as_csv(filters.get("resolutions", {}).get("include", [])),
        excluded_resolutions=_as_csv(filters.get("resolutions", {}).get("exclude", [])),
        folders=_as_csv(filters.get("folders", {}).get("include", [])),
        excluded_folders=_as_csv(filters.get("folders", {}).get("exclude", [])),
        is_generated=filters.get("generated"),
        marker_ids=_as_csv(marker_include),
        excluded_marker_ids=_as_csv(marker_exclude),
        tag_ids=_as_csv(tag_include),
        excluded_tag_ids=_as_csv(tag_exclude),
        tool_ids=_as_csv(filters.get("tools", {}).get("include", [])),
        excluded_tool_ids=_as_csv(filters.get("tools", {}).get("exclude", [])),
        exclude_expired=False,
        asset_id_column=Asset.id if scope == "assets" else None,
        expiration_column=Asset.expires_at,
    )
    stmt = _apply_created_at_filters(stmt, filters.get("created_at"))

    if sort_by == "created_desc":
        stmt = stmt.order_by(MediaItem.created_date.desc().nulls_last(), MediaItem.id.desc())
    elif sort_by == "created_asc":
        stmt = stmt.order_by(MediaItem.created_date.asc().nulls_last(), MediaItem.id.asc())
    elif sort_by == "indexed_desc":
        stmt = stmt.order_by(MediaItem.indexed_date.desc(), MediaItem.id.desc())
    elif sort_by == "indexed_asc":
        stmt = stmt.order_by(MediaItem.indexed_date.asc(), MediaItem.id.asc())
    elif sort_by == "random":
        seed = random_seed if random_seed is not None else 42
        seed_multiplier = literal(seed | 1)
        product = MediaItem.random_sort_value * seed_multiplier
        transformed = product - func.cast(product, Integer)
        stmt = stmt.order_by(transformed, MediaItem.id.asc())
    else:
        stmt = stmt.order_by(MediaItem.created_date.desc().nulls_last(), MediaItem.id.desc())

    return stmt


def _browse_schema() -> Dict[str, Any]:
    schema = {
        "action": "browse",
        "filters": {
            "query": {"type": "string", "description": "Prompt substring search"},
            "prompt_query": {"type": "string"},
            "generated": {"type": "boolean"},
            "media_types": {
                "type": "facet",
                "include_exclude": True,
                "values": STATIC_MEDIA_TYPES,
            },
            "resolutions": {
                "type": "facet",
                "include_exclude": True,
                "values": STATIC_RESOLUTIONS,
            },
            "folders": {
                "type": "facet",
                "include_exclude": True,
                "discovery": "library(action='browse_options', facet='folders', ...)",
            },
            "tags": {
                "type": "facet",
                "include_exclude": True,
                "discovery": "library(action='browse_options', facet='tags', ...)",
            },
            "markers": {
                "type": "facet",
                "include_exclude": True,
                "discovery": "library(action='browse_options', facet='markers', ...)",
            },
            "tools": {
                "type": "facet",
                "include_exclude": True,
                "discovery": "library(action='browse_options', facet='tools', ...)",
            },
            "created_at": {
                "type": "object",
                "fields": {"after": "ISO datetime", "before": "ISO datetime"},
            },
        },
        "sort_options": STATIC_SORTS,
        "option_facets": OPTION_FACETS,
        "notes": [
            "Use browse_options for high-cardinality facets like tags, folders, markers, and tools.",
            "For tags and markers, browse consumes IDs or exact names; browse_options returns IDs for dynamic facets.",
        ],
    }
    for field in sorted(TEXT_FIELDS):
        schema["filters"][field] = {
            "type": "string | string[] | {include?: string[], exclude?: string[], match?: string, mode?: string}",
            "match": "contains (default) | exact | glob (* and ? only); case-insensitive",
            "mode": "any (default) | all; combines included terms; excluded terms must all be absent",
        }
    schema["filters"]["media_ids"] = {"type": "integer[]", "description": "Restrict to these exact payload IDs (up to 500)"}
    schema["scopes"] = {
        "assets": "Default: current active library Assets, scoped to the chat project when present.",
        "media": "Explicit profile-wide search of nondeleted, nonephemeral payloads, including intermediates and historical revisions. No tags/markers.",
        "chat": "Media generated, shown or attached in this chat, including intermediates never committed to the library. No tags/markers.",
    }
    schema["sdk"] = {
        "find": "await stimma.library.query(filters=None, query=None, tags=None, limit=20, offset=0, sort_by='created_desc', random_seed=None, scope='assets')",
        "schema": "await stimma.library.schema()",
        "options": "await stimma.library.options(facet, filters=None, query=None, limit=25, cursor=None, scope='assets')",
        "inspect": "await stimma.library.inspect(media_ids)",
        "lineage": "await stimma.library.lineage(media_id=None, media_ids=None, direction='parents', relationship='derived', filters=None, limit=20, offset=0)",
    }
    schema["notes"] += [
        "Text filters combine with AND. Prompts search extracted, rendered, and original user prompts; query searches the same prompt fields.",
        "models, loras, task_types, and direct_tools describe the item's OWN recorded generation. tools is the legacy ancestor-inclusive tool facet.",
        "Model/LoRA/filename exact and glob matching accepts a full path or basename. SQL % and _ are literal characters. Glob brackets are literal.",
        "Use inspect(media_ids) for batch metadata without copying files; get copies one file into the workspace.",
        "Use lineage(media_ids, direction='parents|children|ancestors|descendants', relationship='derived|inspired|all'). Edges preserve source/output IDs and input order for pairing.",
        "Lineage filters select the source (upstream) or output (downstream); they never prune intermediate traversal. Results are paginated edges with endpoint summaries.",
        "Lineage traverses recorded relational edges, including retained intermediates; metadata history snapshots are separately available through inspect. Missing history is not proof of no ancestry.",
        "Use limit/offset for browse and lineage pages; SDK query returns the full browse page including total/has_more. SDK search/browse retain list results for compatibility.",
    ]
    return schema


def _cursor_to_offset(cursor: Optional[str]) -> int:
    if not cursor:
        return 0
    try:
        value = int(cursor)
        if value < 0:
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ValueError("cursor must be a next_cursor returned by browse_options") from None


async def _browse_options_static(
    session: AsyncSession,
    facet: str,
    filters: Dict[str, Any],
    scope: str = "assets",
    project_id: Optional[int] = None,
    chat_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    stmt = await _build_browse_query(session, _copy_filters_without_facet(filters, facet), "created_desc", None, scope, project_id, chat_id)
    base_subquery = stmt.with_only_columns(MediaItem.id, MediaItem.file_format, MediaItem.megapixels, MediaItem.generation_metadata).subquery()
    result_rows: List[Dict[str, Any]] = []

    if facet == "media_types":
        conditions = {
            "images": MediaItem.file_format.in_(["jpg", "jpeg", "png", "gif", "webp", "bmp"]),
            "videos": MediaItem.file_format.in_(["mp4", "webm", "mov", "avi", "mkv"]),
            "audio": MediaItem.file_format.in_(["mp3", "wav", "flac", "aac", "m4a", "ogg"]),
            "text": MediaItem.file_format.in_(["md"]),
            "sets": MediaItem.file_format.in_(["stimmaset.json"]),
            "grids": MediaItem.file_format.in_(["stimmagrid.json"]),
            "sprites": MediaItem.file_format.in_(["stimmasprite.json"]),
            "structured": MediaItem.file_format.in_(["md", "stimmaset.json", "stimmagrid.json", "stimmasprite.json"]),
        }
        for label in STATIC_MEDIA_TYPES:
            count_stmt = select(func.count()).select_from(MediaItem).where(
                MediaItem.id.in_(select(base_subquery.c.id)),
                conditions[label],
            )
            count = (await session.execute(count_stmt)).scalar() or 0
            result_rows.append({"value": label, "label": label, "count": count})
        return result_rows

    if facet == "resolutions":
        bins = {
            "small": MediaItem.megapixels < 0.8,
            "medium": and_(MediaItem.megapixels >= 0.8, MediaItem.megapixels < 1.5),
            "large": and_(MediaItem.megapixels >= 1.5, MediaItem.megapixels < 3.0),
            "huge": MediaItem.megapixels >= 3.0,
        }
        for label in STATIC_RESOLUTIONS:
            count_stmt = select(func.count()).select_from(MediaItem).where(
                MediaItem.id.in_(select(base_subquery.c.id)),
                bins[label],
            )
            count = (await session.execute(count_stmt)).scalar() or 0
            result_rows.append({"value": label, "label": label, "count": count})
        return result_rows

    generated_count = (
        await session.execute(
            select(func.count()).select_from(MediaItem).where(
                MediaItem.id.in_(select(base_subquery.c.id)),
                MediaItem.generation_metadata.isnot(None),
            )
        )
    ).scalar() or 0
    imported_count = (
        await session.execute(
            select(func.count()).select_from(MediaItem).where(
                MediaItem.id.in_(select(base_subquery.c.id)),
                MediaItem.generation_metadata.is_(None),
            )
        )
    ).scalar() or 0
    return [
        {"value": True, "label": "generated", "count": generated_count},
        {"value": False, "label": "imported", "count": imported_count},
    ]


async def _browse_options_dynamic(
    session: AsyncSession,
    facet: str,
    filters: Dict[str, Any],
    query: str,
    limit: int,
    offset: int,
    scope: str = "assets",
    project_id: Optional[int] = None,
    chat_id: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[int]]:
    base_stmt = await _build_browse_query(session, _copy_filters_without_facet(filters, facet), "created_desc", None, scope, project_id, chat_id)
    if scope != "assets" and facet in {"tags", "markers"}:
        raise ValueError("tags/markers facets require scope='assets'")
    asset_media_ids = base_stmt.with_only_columns(
        MediaItem.id.label("media_id"),
        (Asset.id if scope == "assets" else literal(None)).label("asset_id"),
    ).subquery()
    search = f"%{query.lower()}%" if query else None

    if facet in METADATA_FACETS:
        values = metadata_values(facet, select(asset_media_ids.c.media_id))
        stmt = select(values.c.value.label("id"), values.c.value.label("label"),
                      func.count(func.distinct(values.c.media_id)).label("count")).where(
            values.c.value.is_not(None), values.c.value != "").group_by(values.c.value)
        if query:
            stmt = stmt.where(text_match(values.c.value, query))
        stmt = stmt.order_by(func.count(func.distinct(values.c.media_id)).desc(), values.c.value)
    elif facet == "tags":
        stmt = (
            select(
                Tag.id.label("id"),
                Tag.tag_text.label("label"),
                func.count(func.distinct(AssetTag.asset_id)).label("count"),
            )
            .join(
                AssetTag,
                (AssetTag.tag_id == Tag.id) & AssetTag.deleted_at.is_(None),
            )
            .join(asset_media_ids, asset_media_ids.c.asset_id == AssetTag.asset_id)
            .group_by(Tag.id, Tag.tag_text)
        )
        if search:
            stmt = stmt.where(func.lower(Tag.tag_text).ilike(search))
        stmt = stmt.order_by(func.count(func.distinct(AssetTag.asset_id)).desc(), Tag.tag_text.asc())
    elif facet == "markers":
        stmt = (
            select(
                Marker.id.label("id"),
                Marker.name.label("label"),
                func.count(func.distinct(AssetMarker.asset_id)).label("count"),
            )
            .join(
                AssetMarker,
                and_(
                    AssetMarker.marker_id == Marker.id,
                    AssetMarker.source != "suppressed",
                    AssetMarker.deleted_at.is_(None),
                ),
            )
            .join(asset_media_ids, asset_media_ids.c.asset_id == AssetMarker.asset_id)
            .group_by(Marker.id, Marker.name)
        )
        if search:
            stmt = stmt.where(func.lower(Marker.name).ilike(search))
        stmt = stmt.order_by(func.count(func.distinct(AssetMarker.asset_id)).desc(), Marker.name.asc())
    elif facet == "tools":
        stmt = (
            select(
                MediaToolLineage.full_tool_id.label("id"),
                MediaToolLineage.full_tool_id.label("label"),
                func.count(func.distinct(MediaToolLineage.media_id)).label("count"),
            )
            .join(asset_media_ids, asset_media_ids.c.media_id == MediaToolLineage.media_id)
            .group_by(MediaToolLineage.full_tool_id)
        )
        if search:
            stmt = stmt.where(func.lower(MediaToolLineage.full_tool_id).ilike(search))
        stmt = stmt.order_by(func.count(func.distinct(MediaToolLineage.media_id)).desc(), MediaToolLineage.full_tool_id.asc())
    elif facet == "folders":
        file_paths = (await session.execute(
            select(MediaItem.file_path).where(
                MediaItem.id.in_(select(asset_media_ids.c.media_id))
            )
        )).scalars().all()
        counts: Dict[str, int] = {}
        for file_path in file_paths:
            if not file_path:
                continue
            folder = str(Path(file_path).parent)
            if query and query.lower() not in folder.lower():
                continue
            counts[folder] = counts.get(folder, 0) + 1
        ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        page = ordered[offset: offset + limit + 1]
        items = [{"id": folder, "label": folder, "count": count} for folder, count in page[:limit]]
        next_cursor = str(offset + limit) if len(page) > limit else None
        return items, next_cursor, len(ordered)
    else:
        return [], None, 0

    all_rows = (await session.execute(stmt.offset(offset).limit(limit + 1))).all()
    items = [{"id": row.id, "label": row.label, "count": row.count} for row in all_rows[:limit]]
    next_cursor = str(offset + limit) if len(all_rows) > limit else None
    total_estimate = offset + len(all_rows) if next_cursor is None else None
    return items, next_cursor, total_estimate


def _resolve_tool_display_name(tool_id: Optional[str]) -> Optional[str]:
    """Resolve a tool_id to its human-readable display name via the provider registry."""
    if not tool_id:
        return None
    try:
        registry = ProviderRegistry.get_instance()
        provider_tool = registry.get_tool(tool_id)
        if provider_tool:
            _, descriptor = provider_tool
            return descriptor.name
    except Exception:
        pass
    return None


def _parse_generation_metadata(item: MediaItem) -> Optional[Dict[str, Any]]:
    """Parse generation metadata JSON if present."""
    if not item.generation_metadata:
        return None
    try:
        parsed = json.loads(item.generation_metadata)
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _best_prompt(item: MediaItem, generation_metadata: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The prompt the model received, so it can be read and reused as it stands. What a
    person typed can hold prompt box syntax ({a|b}, saved names) that means nothing in an
    agent's prompt; _written_prompt gives that beside it."""
    gen = generation_metadata if generation_metadata is not None else _parse_generation_metadata(item)
    rendered_prompt = gen.get("prompt") if isinstance(gen, dict) else None
    return rendered_prompt or _original_prompt(gen) or item.extracted_prompt


def _original_prompt(gen: Optional[Dict[str, Any]]) -> Optional[str]:
    meta = gen.get("prompt_metadata") if isinstance(gen, dict) else None
    original = meta.get("original_prompt") if isinstance(meta, dict) else None
    return original if isinstance(original, str) and original.strip() else None


def _written_prompt(item: MediaItem, generation_metadata: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """{"written_prompt": ...} when the prompt was written differently from how it was
    sent (filled in or rewritten), under the name media_info uses; else {}."""
    gen = generation_metadata if generation_metadata is not None else _parse_generation_metadata(item)
    written = _original_prompt(gen)
    if not written or written.strip() == (_best_prompt(item, gen) or "").strip():
        return {}
    return {"written_prompt": written}


def _build_generation_history(
    item: MediaItem,
    generation_metadata: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Mirror the slideshow history panel structure for agent consumption."""
    def history_params(entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        params = dict((entry or {}).get("parameters") or {})
        if params.get("seed") is None and (entry or {}).get("seed") is not None:
            params["seed"] = entry["seed"]
        return params

    gen = generation_metadata if generation_metadata is not None else _parse_generation_metadata(item)
    if not gen:
        return [{
            "media_id": item.id,
            "task_type": None,
            "is_imported": True,
            "model": None,
            "generator": None,
            "prompt": item.extracted_prompt or None,
            "negative_prompt": None,
            "parameters": {
                "width": item.width,
                "height": item.height,
            },
            "generated_at": item.indexed_date.isoformat() if item.indexed_date else None,
            "source_inputs": [],
            "tool_id": None,
            "raw_metadata": item.raw_metadata or None,
        }]

    params = history_params(gen)
    history = []
    step = {
        "media_id": item.id,
        "task_type": gen.get("task_type"),
        "model": gen.get("model"),
        "generator": gen.get("generator"),
        "prompt": gen.get("prompt"),
        "negative_prompt": gen.get("negative_prompt") or params.get("negative_prompt"),
        "parameters": dict(params),
        "generated_at": gen.get("generated_at"),
        "source_inputs": gen.get("source_inputs") if isinstance(gen.get("source_inputs"), list) else [],
        "tool_id": gen.get("tool_id") or None,
        "tool_name": _resolve_tool_display_name(gen.get("tool_id")),
    }

    if gen.get("source") == "external":
        step["is_imported"] = True
        step["raw_metadata"] = item.raw_metadata or None
        loras = gen.get("loras")
        if isinstance(loras, list) and loras:
            step["parameters"]["loras"] = [
                {
                    "lora": lora.get("name"),
                    "weight": lora.get("weight"),
                }
                for lora in loras
                if isinstance(lora, dict)
            ]

    history.append(step)

    lineage_trace = gen.get("lineage_trace")
    if isinstance(lineage_trace, list) and lineage_trace:
        for ancestor in reversed(lineage_trace):
            if not isinstance(ancestor, dict):
                continue
            ancestor_params = history_params(ancestor)
            history.append({
                "media_id": ancestor.get("media_id"),
                "task_type": ancestor.get("task_type"),
                "model": ancestor.get("model"),
                "generator": ancestor.get("generator"),
                "prompt": ancestor.get("prompt") or ancestor.get("prompt_preview"),
                "negative_prompt": ancestor.get("negative_prompt") or ancestor_params.get("negative_prompt"),
                "parameters": ancestor_params,
                "generated_at": ancestor.get("generated_at"),
                "source_inputs": ancestor.get("source_inputs") if isinstance(ancestor.get("source_inputs"), list) else [],
                "tool_id": ancestor.get("tool_id") or None,
                "tool_name": _resolve_tool_display_name(ancestor.get("tool_id")),
            })

    return history


def _normalize_loras_for_input(loras: Any) -> List[Dict[str, Any]]:
    """Coerce stored LoRA dicts into the shape call_tool expects.

    Storage records LoRAs as {"lora": <path>, "weight": w} (the generation
    queue's shape), but call_tool inputs require {"path": <name>, "weight": w}.
    Accepts any of path/lora/name so reproduction round-trips losslessly.
    """
    out: List[Dict[str, Any]] = []
    for lora in loras or []:
        if not isinstance(lora, dict):
            continue
        path = lora.get("path") or lora.get("lora") or lora.get("name")
        if not path:
            continue
        out.append({"path": path, "weight": lora.get("weight", 1.0)})
    return out


def build_generation_params(
    item: MediaItem,
    generation_metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a call_tool-ready input dict that reproduces a media item.

    The output is a flat dict spreadable straight into call_tool /
    stimma.call_tool: tool_id at top level, seed at top level (not nested in
    parameters), LoRAs normalized to [{path, weight}], and input_images
    populated from recorded source images for image-to-image reproduction.
    Storage and execution use different schemas; this is the adapter.
    """
    gen = generation_metadata if generation_metadata is not None else _parse_generation_metadata(item)
    gen = gen or {}
    stored = dict(gen.get("parameters") or {})
    params: Dict[str, Any] = {}

    tool_id = item.tool_id or gen.get("tool_id")
    if tool_id:
        params["tool_id"] = tool_id

    # Reproduction must use the prompt actually sent to the generator — wildcards
    # already resolved and auto-improve already applied — not the pre-processing
    # user input. Original/extracted only when no rendered prompt was recorded
    # (older or externally imported items).
    prompt = _best_prompt(item, gen)
    if prompt:
        params["prompt"] = prompt

    # Carry over every stored generation parameter for faithful reproduction
    # (steps, cfg, guidance, sampler, scheduler, and any provider-specific keys),
    # except the few whose reproduction shape differs from storage — handled below.
    _RESHAPED_KEYS = {"seed", "loras", "width", "height", "prompt", "negative_prompt"}
    for key, value in stored.items():
        if value is None or key in _RESHAPED_KEYS:
            continue
        params[key] = value

    # seed → top-level input key (call_tool reads seed from inputs, not parameters)
    seed = stored.get("seed")
    if seed is None:
        seed = gen.get("seed")
    if seed is not None:
        params["seed"] = seed

    negative_prompt = gen.get("negative_prompt") or stored.get("negative_prompt")
    if negative_prompt:
        params["negative_prompt"] = negative_prompt

    loras = _normalize_loras_for_input(stored.get("loras"))
    if loras:
        params["loras"] = loras

    if item.width:
        params["width"] = item.width
    if item.height:
        params["height"] = item.height

    source_ids: List[int] = []
    for entry in gen.get("source_inputs") or []:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("media_id")
        if mid and entry.get("role") in (None, "source_image", "input_image"):
            source_ids.append(mid)
    if source_ids:
        params["input_images"] = source_ids

    return params


async def fetch_generation_params(
    session: AsyncSession,
    media_id: Optional[int],
) -> Dict[str, Any]:
    """Load a media item and return its call_tool-ready reproduction params.

    Raises ValueError if the item is missing/deleted. The returned dict is the
    flat, spreadable params (see build_generation_params)."""
    if not media_id:
        raise ValueError("media_id is required")
    result = await session.execute(select(MediaItem).where(MediaItem.id == media_id))
    item = result.scalar_one_or_none()
    if not item:
        raise ValueError(f"Media {media_id} not found")
    if item.deleted_at:
        raise ValueError(f"Media {media_id} has been deleted")
    return build_generation_params(item, _parse_generation_metadata(item))


# Generation inputs every image/media tool understands. These stay portable when
# reusing a prior result's parameters via `params_from`, even when a particular
# tool's schema doesn't enumerate them explicitly.
_UNIVERSAL_GEN_KEYS = frozenset(
    {"prompt", "negative_prompt", "seed", "loras", "width", "height"}
)


async def resolve_params_from(
    session: AsyncSession,
    tool_id: str,
    media_id: int,
    explicit: Dict[str, Any],
) -> Dict[str, Any]:
    """Seed a tool call from a prior library item's recorded generation params.

    Starts from ``media_id``'s recorded parameters, then lets explicitly-passed
    values win. Carries knobs only (prompt, seed, loras, dimensions, sampler, …)
    — never the source image's pixels — so reusing settings can't quietly turn a
    generation into an edit; an input-image parameter is for that. A knob the
    caller omits inherits from the source item instead of snapping back to the
    tool's schema default. Precedence: schema default < params_from item <
    explicit. Shared by the agent (run_code) and flow execution paths so both
    behave identically.
    """
    base = await fetch_generation_params(session, media_id)
    if not base.get("tool_id"):
        raise RuntimeError(
            f"Media {media_id} has no recorded generation parameters "
            f"(imported or externally-created image) — nothing for params_from to reuse."
        )
    base.pop("tool_id", None)       # provenance, not a tool input
    base.pop("input_images", None)  # content, not a setting — never inherit pixels

    # Cross-tool safety: reusing settings into a *different* tool keeps only the
    # knobs it accepts (plus the universal generation inputs), so params it
    # doesn't understand are dropped rather than forwarded and rejected.
    try:
        from providers.registry import ProviderRegistry
        provider_tool = ProviderRegistry.get_instance().get_tool(tool_id)
    except Exception:
        provider_tool = None
    if provider_tool:
        props = set((provider_tool[1].parameter_schema or {}).get("properties") or {})
        base = {k: v for k, v in base.items() if k in props or k in _UNIVERSAL_GEN_KEYS}

    return {**base, **explicit}


@tool(
    name="library",
    description=(
        "Search, retrieve, save, and browse the media library. "
        "Manage tags, markers, collections and projects on Assets. For tag/marker/collection/project actions you can "
        "target an item by the media_id you already have (from show/create_layout/media_info/"
        "generation) — it resolves to the owning Asset automatically; you do NOT need to look up "
        "an asset_id first. Browse/search results return both asset_id and media_id. "
        "Find with browse (structured filters, glob matching, pagination); discover fields/values with browse_schema/browse_options. "
        "Inspect batches without file copies using inspect. Traverse parents/children or ancestors/descendants with lineage, which returns source/output edges for pairing. "
        "generation_params returns the exact parameters that made an image; to change only some of them, call the same tool with params_from=<media_id>. "
        "To organize work into a project, use the project action: create the project, add Assets and collections to it, "
        "and bring this chat along with move_chat."
    ),
    parameters=[
        ToolParameter("action", "string", "search | inspect | get | generation_params | browse | browse_schema | browse_options | save | lineage | tag | marker | collection | project"),
        ToolParameter("query", "string", "Text query. Search matches against generation prompts by default (best signal). Use search_fields to broaden.", required=False),
        ToolParameter("search_fields", "string", "prompt (default) | all — which fields search.query matches. Structured filters compose with search too.", required=False),
        ToolParameter("media_id", "integer", "Exact Media payload ID. Used for get/lineage, and ALSO accepted as the target for tag/marker/collection actions (resolved to its owning Asset — just pass the media_id you already have).", required=False),
        ToolParameter("media_ids", "array", "Exact Media payload IDs for payload operations, or as bulk targets for tag/marker/collection actions.", required=False, items={"type": "integer"}),
        ToolParameter("asset_id", "integer", "Asset ID for tag/marker/collection actions. Optional — if you only have a media_id, pass that instead (do not mix asset and media IDs in one call).", required=False),
        ToolParameter("asset_ids", "array", "Asset IDs for bulk tag/marker/collection actions. Optional — media_ids works too.", required=False, items={"type": "integer"}),
        ToolParameter("tags", "array", "Filter by tag names (browse) or tag names to add/remove (tag action)", required=False, items={"type": "string"}),
        ToolParameter("limit", "integer", "Max results, default 20", required=False),
        ToolParameter("offset", "integer", "Browse result offset, default 0", required=False),
        ToolParameter("filters", "object", "Structured search/browse/options filters, or reached-endpoint filters for lineage. Call browse_schema for fields and glob matching.", required=False),
        ToolParameter("scope", "string", "assets (default, current library/project) | media (explicit profile-wide retained payloads, including intermediates and old revisions) | chat (everything generated, shown or attached in this chat, newest first — use it to find earlier results here). For browse/search/options.", required=False),
        ToolParameter("direction", "string", "Lineage: parents (default) | children | ancestors | descendants. Recursive traversal follows recorded edges, preserving pairs.", required=False),
        ToolParameter("relationship", "string", "Lineage: derived (default) | inspired | all. Filters apply to the reached endpoint, not intermediate traversal.", required=False),
        ToolParameter("sort_by", "string", "Browse sort: created_desc | created_asc | indexed_desc | indexed_asc | random", required=False),
        ToolParameter("random_seed", "integer", "Seed for random browse ordering", required=False),
        ToolParameter("facet", "string", "Facet name for browse_options", required=False),
        ToolParameter("cursor", "string", "Opaque cursor for browse_options pagination", required=False),
        ToolParameter("path", "string", "Workspace filename to save (save action)", required=False),
        ToolParameter("save_tags", "array", "Tags to apply on save — only when the user explicitly requests tagging", required=False, items={"type": "string"}),
        ToolParameter("sources", "array", "Save: media this file was made from, so its history shows them. Files made with PIL, numpy, the SDK or a media program in bash already list theirs; add any that could not be seen.", required=False, items={"type": "integer"}),
        ToolParameter("marker_name", "string", "Marker name (marker action). Markers are a FIXED, curated set (typically 'favorite' and 'library' — the saved-for-later flag) — you cannot create new ones. Use operation='list' if unsure which names exist; 'add' only applies an existing marker.", required=False),
        ToolParameter("collection_name", "string", "Collection name (collection action)", required=False),
        ToolParameter("collection_id", "integer", "Collection ID (collection action)", required=False),
        ToolParameter("section_name", "string", "Section name (collection action)", required=False),
        ToolParameter("section_id", "integer", "Section ID (collection action)", required=False),
        ToolParameter("project_name", "string", "Project name (project action): the name for create/rename, or to pick a project by name.", required=False),
        ToolParameter("target_project_id", "integer", "Project ID (project action), from project list or create. Picks the project to add to, remove from, rename, or move this chat into.", required=False),
        ToolParameter("operation", "string", "Default: add. Supported ops differ by action — tag: add | remove | list ('add' creates missing tags); marker: add | remove | list ('add' applies an existing marker only — markers cannot be created here); collection: add | remove | move | list | contents | create | delete | rename | create_section | rename_section | delete_section | set_collapsed. Collection 'add' auto-creates the collection if collection_name doesn't exist yet — no separate create needed. Move relocates items to a target section. project: list | create | rename | add | remove | move_chat. Project 'add' puts Assets (asset_ids/media_ids) and/or a whole collection (collection_id/collection_name) into the project; 'remove' takes Assets out of it; 'move_chat' moves this chat, its files and history into the project (it happens when your turn ends).", required=False),
    ],
)
async def library(
    action: str,
    query: Optional[str] = None,
    search_fields: Optional[str] = None,
    media_id: Optional[int] = None,
    media_ids: Optional[List[int]] = None,
    asset_id: Optional[int] = None,
    asset_ids: Optional[List[int]] = None,
    tags: Optional[List[str]] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    filters: Optional[Dict[str, Any]] = None,
    scope: Optional[str] = None,
    direction: Optional[str] = None,
    relationship: Optional[str] = None,
    sort_by: Optional[str] = None,
    random_seed: Optional[int] = None,
    facet: Optional[str] = None,
    cursor: Optional[str] = None,
    path: Optional[str] = None,
    save_tags: Optional[List[str]] = None,
    sources: Optional[List[int]] = None,
    marker_name: Optional[str] = None,
    collection_name: Optional[str] = None,
    collection_id: Optional[int] = None,
    section_name: Optional[str] = None,
    section_id: Optional[int] = None,
    project_name: Optional[str] = None,
    target_project_id: Optional[int] = None,
    operation: Optional[str] = None,
    **kwargs,
) -> str:
    session: AsyncSession = kwargs.get("session")
    workspace_dir: Optional[Path] = kwargs.get("workspace_dir")

    if not session:
        return "Error: No database session available"

    action = action.lower().strip()
    op = (operation or "add").lower().strip()

    project_id = kwargs.get("project_id")
    if action in {"search", "browse", "browse_options", "lineage"}:
        _validate_page(limit if limit is not None else 20, offset if offset is not None else 0)
    query_actions = {
        "search": {"query", "search_fields", "tags", "limit", "offset", "filters", "scope", "sort_by", "random_seed"},
        "browse": {"query", "tags", "limit", "offset", "filters", "scope", "sort_by", "random_seed"},
        "browse_schema": set(),
        "browse_options": {"facet", "filters", "query", "limit", "cursor", "scope"},
        "inspect": {"media_id", "media_ids"},
        "lineage": {"media_id", "media_ids", "direction", "relationship", "filters", "limit", "offset"},
    }
    if action in query_actions:
        context_keys = {"session", "workspace_dir", "project_workspace_dir", "project_id", "chat_id", "interrupt_checker"}
        unknown = [key for key in kwargs if key not in context_keys and not key.startswith("_")]
        if unknown:
            raise ValueError(f"Unknown library arguments: {sorted(unknown)}. Put supported criteria in filters; see browse_schema.")
        arguments = locals().copy()
        parameter_names = {"query", "search_fields", "media_id", "media_ids", "asset_id", "asset_ids", "tags", "limit", "offset", "filters", "scope", "direction", "relationship", "sort_by", "random_seed", "facet", "cursor", "path", "save_tags", "sources", "marker_name", "collection_name", "collection_id", "section_name", "section_id", "project_name", "target_project_id", "operation"}
        invalid = [name for name in parameter_names - query_actions[action] if arguments[name] is not None]
        if invalid:
            raise ValueError(f"{action} does not accept {sorted(invalid)}; use browse_schema for query capabilities")

    if action == "search":
        return await _search(session, query, search_fields, limit or 20, project_id=project_id,
                             filters=filters, tags=tags, offset=offset or 0, scope=scope or "assets", sort_by=sort_by, random_seed=random_seed,
                             chat_id=kwargs.get("chat_id"))
    elif action == "browse":
        return await _browse(session, query, tags, filters, sort_by, random_seed, limit or 20, offset or 0, project_id=project_id, scope=scope or "assets",
                             chat_id=kwargs.get("chat_id"))
    elif action == "browse_schema":
        return json.dumps(_browse_schema(), default=str)
    elif action == "browse_options":
        return await _browse_options(session, facet, filters, query, limit or 25, cursor, scope=scope or "assets", project_id=project_id,
                                     chat_id=kwargs.get("chat_id"))
    elif action == "inspect":
        from ..library_graph import inspect_media
        return json.dumps(await inspect_media(session, _validate_media_ids(_collect_media_ids(media_id, media_ids))), default=str)
    elif action == "get":
        return await _get(session, media_id, workspace_dir)
    elif action == "generation_params":
        return await _generation_params(session, media_id)
    elif action == "save":
        return await _save(session, path, workspace_dir, save_tags, project_id=project_id,
                           sources=sources)
    elif action == "lineage":
        from ..library_graph import traverse_lineage
        return json.dumps(await traverse_lineage(session, _validate_media_ids(_collect_media_ids(media_id, media_ids)),
            direction=direction or "parents", relationship=relationship or "derived", filters=filters,
            limit=limit or 20, offset=offset or 0), default=str)
    elif action == "tag":
        return await _tag(
            session, asset_id, asset_ids, media_id, media_ids, tags, op
        )
    elif action == "marker":
        return await _marker(
            session, asset_id, asset_ids, media_id, media_ids, marker_name, op
        )
    elif action == "collection":
        project_id = kwargs.get("project_id")
        return await _collection(
            session,
            asset_id,
            asset_ids,
            media_id,
            media_ids,
            collection_name,
            collection_id,
            section_name,
            section_id,
            op,
            project_id=project_id,
        )
    elif action == "project":
        return await _project(
            session,
            operation=op,
            asset_id=asset_id,
            asset_ids=asset_ids,
            media_id=media_id,
            media_ids=media_ids,
            collection_name=collection_name,
            collection_id=collection_id,
            project_name=project_name,
            target_project_id=target_project_id,
            chat_id=kwargs.get("chat_id"),
            current_project_id=kwargs.get("project_id"),
        )
    else:
        return (
            "Error: Unknown action "
            f"'{action}'. Use: search, inspect, get, generation_params, browse, browse_schema, browse_options, "
            "save, lineage, tag, marker, collection, project"
        )


async def _search(
    session: AsyncSession,
    query: str | list[str] | None,
    search_fields: Optional[str],
    limit: int,
    project_id: Optional[int] = None,
    filters=None,
    tags=None,
    offset=0,
    scope="assets",
    sort_by=None,
    random_seed=None,
    chat_id=None,
) -> str:
    if not query:
        return "Error: query is required for search"

    fields = (search_fields or "prompt").lower().strip()
    valid_fields = {"prompt", "all"}
    if fields not in valid_fields:
        return f"Error: search_fields must be one of: {', '.join(sorted(valid_fields))}"

    normalized = _normalize_filters(filters)
    key = {"prompt": "prompt_query", "all": "query"}[fields]
    if key in normalized:
        raise ValueError(f"Pass either query/search_fields or filters.{key}, not both")
    normalized[key] = normalize_match(query, key)
    page = json.loads(await _browse(session, None, tags, normalized, sort_by, random_seed,
                                   limit, offset, project_id=project_id, scope=scope, chat_id=chat_id))
    return json.dumps(page["items"], default=str) if page["items"] else "No results found."


def _prompt_snippet(item: MediaItem, terms: list[str]) -> str:
    """Show the match even when it is late in a long prompt or only in the original wording."""
    gen = _parse_generation_metadata(item) or {}
    prompts = [_best_prompt(item, gen), _original_prompt(gen), item.extracted_prompt]
    fallback = ""
    for prompt in prompts:
        if not isinstance(prompt, str) or not prompt.strip():
            continue
        text = " ".join(prompt.split())
        if not fallback:
            fallback = text[:160] + ("…" if len(text) > 160 else "")
        lower = text.lower()
        pos = min((i for t in terms if (i := lower.find(t.lower())) >= 0), default=-1)
        if pos >= 0:
            start = max(0, min(pos - 48, len(text) - 160))
            return ("…" if start else "") + text[start:start + 160] + ("…" if start + 160 < len(text) else "")
    return fallback


async def _inventory_rows(session, matches, filters):
    """Fetch markers and direct parents once per page, without walking each item's history."""
    from ..library_graph import live_media

    markers, parents = {}, {}
    assets = {asset_id for _, asset_id, _, _ in matches if asset_id is not None}
    if assets:
        rows = await session.execute(
            select(AssetMarker.asset_id, Marker.name).join(Marker, Marker.id == AssetMarker.marker_id)
            .where(AssetMarker.asset_id.in_(assets), AssetMarker.deleted_at.is_(None),
                   AssetMarker.source != "suppressed").order_by(Marker.name)
        )
        for asset_id, name in rows:
            markers.setdefault(asset_id, []).append(name)
    rows = await session.execute(
        select(MediaLineage.media_id, MediaLineage.source_media_id)
        .join(MediaItem, MediaItem.id == MediaLineage.source_media_id)
        .where(MediaLineage.media_id.in_([item.id for item, *_ in matches]),
               MediaLineage.relationship_type == "derived", *live_media())
        .order_by(MediaLineage.source_order, MediaLineage.id)
    )
    for output, source in rows:
        parents.setdefault(output, []).append(source)
    terms = [t for key in ("query", "prompt_query") for t in filters.get(key, {}).get("include", [])]
    return [
        {"media_id": item.id, "asset_id": asset_id, "file_format": item.file_format,
         "width": item.width, "height": item.height, "duration": item.duration,
         "snippet": _prompt_snippet(item, terms), "markers": markers.get(asset_id, []),
         "speech": {"state": outcome, "text": spoken[:160] + ("…" if len(spoken) > 160 else "")} if outcome else None,
         "parent_ids": list(dict.fromkeys(parents.get(item.id, []))), "file_unavailable": bool(item.file_unavailable)}
        for item, asset_id, outcome, spoken in matches
    ]


async def _browse(
    session: AsyncSession,
    query: Optional[str],
    tags: Optional[List[str]],
    filters: Optional[Dict[str, Any]],
    sort_by: Optional[str],
    random_seed: Optional[int],
    limit: int,
    offset: int,
    project_id: Optional[int] = None,
    scope: str = "assets",
    chat_id: Optional[int] = None,
    inventory: bool = False,
) -> str:
    _validate_page(limit, offset)
    normalized_filters = _normalize_filters(filters)
    if tags:
        normalized_filters.setdefault("tags", {})
        existing = normalized_filters["tags"].get("include", [])
        normalized_filters["tags"]["include"] = list(dict.fromkeys(existing + tags))
    if query:
        if "query" in normalized_filters:
            raise ValueError("Pass query or filters.query, not both")
        normalized_filters["query"] = normalize_match(query, "query")

    sort_spec = _sort_spec(sort_by, random_seed)
    stmt = await _build_browse_query(
        session,
        normalized_filters,
        sort_spec["by"],
        sort_spec.get("random_seed"),
        scope,
        project_id,
        chat_id,
    )
    total_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = (await session.execute(total_stmt)).scalar() or 0
    if inventory:
        # Keep exactly the asset that matched the project and marker filters.
        # Include only already stored dialogue, without fetching word timings
        # or starting a transcription job for each candidate.
        stmt = stmt.outerjoin(MediaSpeech, and_(
            MediaSpeech.media_id == MediaItem.id, MediaItem.speech_status == "completed",
        )).add_columns(Asset.id if scope == "assets" else literal(None),
                       MediaSpeech.outcome, func.substr(MediaSpeech.text, 1, 161))
        matches = (await session.execute(stmt.limit(limit).offset(offset))).all()
        summaries = await _inventory_rows(session, matches, normalized_filters) if matches else []
    else:
        items = (await session.scalars(stmt.limit(limit).offset(offset))).all()
        asset_ids = await _asset_ids_for_media(session, [item.id for item in items])
        summaries = [_media_summary(item, asset_ids.get(item.id)) for item in items]
    return json.dumps({
        "items": summaries,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": bool(summaries) and offset + len(summaries) < total,
        "applied_filters": normalized_filters,
        "sort": sort_spec,
    }, default=str)


async def _browse_options(
    session: AsyncSession,
    facet: Optional[str],
    filters: Optional[Dict[str, Any]],
    query: Optional[str],
    limit: int,
    cursor: Optional[str],
    scope: str = "assets",
    project_id: Optional[int] = None,
    chat_id: Optional[int] = None,
) -> str:
    if not facet:
        return "Error: facet is required for browse_options"

    normalized_facet = facet.strip().lower()
    if normalized_facet not in OPTION_FACETS:
        return f"Error: Unsupported facet '{facet}'. Use one of: {', '.join(OPTION_FACETS)}"

    normalized_filters = _normalize_filters(filters)
    offset = _cursor_to_offset(cursor)
    _validate_page(limit, offset)

    if normalized_facet in {"media_types", "resolutions", "generated"}:
        items = await _browse_options_static(session, normalized_facet, normalized_filters, scope, project_id, chat_id)
        if query:
            lowered = query.lower()
            items = [item for item in items if lowered in str(item["label"]).lower()]
        sliced = items[offset: offset + limit + 1]
        page = sliced[:limit]
        next_cursor = str(offset + limit) if len(sliced) > limit else None
        return json.dumps({
            "facet": normalized_facet,
            "items": page,
            "next_cursor": next_cursor,
            "total_estimate": len(items),
            "applied_filters": _copy_filters_without_facet(normalized_filters, normalized_facet),
        }, default=str)

    items, next_cursor, total_estimate = await _browse_options_dynamic(
        session,
        normalized_facet,
        normalized_filters,
        query or "",
        limit,
        offset,
        scope,
        project_id,
        chat_id,
    )
    return json.dumps({
        "facet": normalized_facet,
        "items": items,
        "next_cursor": next_cursor,
        "total_estimate": total_estimate,
        "applied_filters": _copy_filters_without_facet(normalized_filters, normalized_facet),
    }, default=str)


async def get_media_for_workspace(
    session: AsyncSession,
    media_id: Optional[int],
    workspace_dir: Optional[Path],
) -> str:
    if not media_id:
        return "Error: media_id is required for get action"

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id)
    )
    item = result.scalar_one_or_none()

    if not item:
        return f"Error: Media {media_id} not found"
    if item.deleted_at:
        return f"Error: Media {media_id} has been deleted"

    if workspace_dir and item.file_path:
        filename = os.path.basename(item.file_path)
        dest = os.path.join(str(workspace_dir), filename)
        try:
            source_path = Path(item.file_path)
            if source_path.is_dir():
                # Directory-based media (e.g., .stimmalayout bundles)
                if os.path.exists(dest):
                    shutil.rmtree(dest)
                shutil.copytree(item.file_path, dest, copy_function=copy_workspace_file)
                from ..file_sources import note_saved_as, source_key
                note_saved_as(workspace_dir, source_key(workspace_dir, Path(dest)), item.id, Path(dest))
            else:
                copy_workspace_file(item.file_path, dest)
        except FileNotFoundError:
            return f"Error: Source file not found at {item.file_path}"
        except Exception as e:
            return f"Error copying file: {e}"
    else:
        filename = os.path.basename(item.file_path) if item.file_path else None

    generation_metadata = _parse_generation_metadata(item)
    if generation_metadata:
        from utils.lineage import expand_lineage
        await expand_lineage(session, {item.id: generation_metadata})
    history = _build_generation_history(item, generation_metadata)
    top_history_step = history[0] if history else {}

    raw_tool_id = item.tool_id or top_history_step.get("tool_id")
    tool_name = _resolve_tool_display_name(raw_tool_id)

    dest_path = os.path.join(str(workspace_dir), filename) if workspace_dir and filename else None

    result_data = {
        "media_id": item.id,
        "filename": filename,
        "path": dest_path,
        "prompt": _best_prompt(item, generation_metadata),
        **_written_prompt(item, generation_metadata),
        "negative_prompt": top_history_step.get("negative_prompt"),
        "history": history,
        "width": item.width,
        "height": item.height,
        "tool_id": raw_tool_id,
        "tool_name": tool_name,
        "created_at": item.created_date.isoformat() if item.created_date else None,
        "generation_metadata": generation_metadata,
    }

    # Include face detection data if available (bbox coordinates are normalized 0-1)
    if item.face_detection_status == "completed":
        face_rows = (await session.execute(
            select(Face).where(Face.media_id == media_id).order_by(Face.confidence.desc())
        )).scalars().all()
        result_data["faces"] = [
            {
                "x": f.bbox_x, "y": f.bbox_y,
                "width": f.bbox_width, "height": f.bbox_height,
                "confidence": round(f.confidence, 3),
            }
            for f in face_rows
        ]
    elif item.face_detection_status != "skipped":
        # Say so: a missing key reads as "this image has no faces".
        result_data["faces"] = None
        result_data["faces_note"] = (
            "Not scanned for faces yet. In run_code, "
            f"await stimma.detect_faces({item.id}) scans it now."
        )

    from ..speech import at_a_glance
    result_data.update(await at_a_glance(session, item))

    return json.dumps(result_data, default=str)


def _compute_file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_source_ids(sources: Any) -> List[int]:
    if sources is None:
        return []
    if isinstance(sources, (int, str)) and not isinstance(sources, bool):
        sources = [sources]
    out: List[int] = []
    for value in sources:
        if isinstance(value, bool):
            raise ValueError("sources must be media ids")
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            raise ValueError(f"sources must be media ids, got {value!r}")
    return out


async def _missing_media_ids(session: AsyncSession, ids: List[int]) -> List[int]:
    if not ids:
        return []
    found = set((await session.execute(select(MediaItem.id).where(MediaItem.id.in_(ids)))).scalars().all())
    return [i for i in ids if i not in found]


def _normalize_source_path(path: str, workspace_dir: Optional[Path]) -> Path:
    source = Path(path)
    if not source.is_absolute():
        if not workspace_dir:
            raise ValueError("No workspace directory available")
        source = workspace_dir / source
    return source


async def save_workspace_file(
    session: AsyncSession,
    path: Optional[str],
    workspace_dir: Optional[Path],
    save_tags: Optional[List[str]],
    provenance: Optional[Dict[str, Any]] = None,
    inspired_by: Optional[int | List[int]] = None,
    project_id: Optional[int] = None,
    metadata_source: str = "agent_v2_run_code",
    materialize_asset: bool = False,
    sources: Optional[List[int]] = None,
    based_on: Optional[int] = None,
    chat_id: Optional[int] = None,
    before_commit: Optional[Callable[[AsyncSession, MediaItem], Awaitable[None]]] = None,
    source_bytes: Optional[bytes] = None,
) -> str:
    """Save a workspace file as library media.

    Without explicit ``provenance``, the file's lineage is the library media
    recorded as going into it (image tags, stimma.ffmpeg, join_video) plus any
    ``sources`` the caller declares; with none of either it lands as a plain
    file. ``based_on`` names the one source it is a changed version of.
    """
    if not path:
        return "Error: path is required for save action"
    try:
        source = _normalize_source_path(path, workspace_dir)
    except ValueError as e:
        return f"Error: {e}"
    if source_bytes is None and not source.exists():
        return f"Error: File not found: {source}"
    try:
        sources = _validate_source_ids(sources)
    except ValueError as e:
        return f"Error: {e}"
    if provenance is None and source_bytes is None and not source.name.lower().endswith(".stimmapackage"):
        from ..file_sources import provenance_for_saved_file
        if based_on is not None and (isinstance(based_on, bool) or not isinstance(based_on, int)):
            return "Error: based_on must be a library media id"
        missing = await _missing_media_ids(session, [*(sources or []), *([based_on] if based_on is not None else [])])
        if missing:
            return f"Error: sources not found in the library: {missing}"
        provenance = await provenance_for_saved_file(session, workspace_dir, source, sources, based_on=based_on)

    is_layout_bundle = source_bytes is None and source.is_dir() and source.name.lower().endswith('.stimmalayout')
    is_package_bundle = source_bytes is None and source.is_dir() and source.name.lower().endswith('.stimmapackage')
    is_bundle = is_layout_bundle or is_package_bundle

    if materialize_asset:
        from asset_service import AssetServiceError, require_asset_format
        fmt = ("stimmalayout" if is_layout_bundle else "stimmapackage"
               if is_package_bundle else source.suffix.lstrip(".").lower())
        for compound in ("stimmasprite.json", "stimmaset.json", "stimmagrid.json"):
            if source.name.lower().endswith("." + compound):
                fmt = compound
                break
        try:
            require_asset_format(fmt)
        except AssetServiceError as exc:
            return f"Error: {exc}"

    # Copy to output folder
    output_folder = _get_default_folder(workspace_dir)
    os.makedirs(output_folder, exist_ok=True)
    dest = os.path.join(output_folder, source.name)

    # Avoid overwriting existing files/dirs
    if os.path.exists(dest):
        if is_bundle:
            bundle_ext = '.stimmalayout' if is_layout_bundle else '.stimmapackage'
            counter = 1
            while os.path.exists(dest):
                stem = source.name[: -len(bundle_ext)]
                dest = os.path.join(output_folder, f"{stem}_{counter}{bundle_ext}")
                counter += 1
        else:
            base, ext = os.path.splitext(source.name)
            counter = 1
            while os.path.exists(dest):
                dest = os.path.join(output_folder, f"{base}_{counter}{ext}")
                counter += 1

    if is_bundle:
        shutil.copytree(str(source), dest)
    elif source_bytes is not None:
        with open(dest, "wb") as fh:
            fh.write(source_bytes)
    else:
        shutil.copy2(str(source), dest)

    # Determine file format
    if is_bundle:
        ext = "stimmalayout" if is_layout_bundle else "stimmapackage"
    else:
        ext = os.path.splitext(dest)[1].lstrip(".").lower()
        if ext == "jpg":
            ext = "jpeg"
        # Compound extensions name a structured document, not a plain JSON file.
        for compound in ("stimmasprite.json", "stimmaset.json", "stimmagrid.json"):
            if dest.lower().endswith("." + compound):
                ext = compound
                break

    # Sprite documents are validated before anything is registered: a broken
    # composition must fail loudly here, not surface as an empty player later.
    sprite_doc = None
    if ext == "stimmasprite.json":
        from sprite_document import load_sprite_document, validate_sprite_document

        sprite_doc = load_sprite_document(dest)
        problems = validate_sprite_document(sprite_doc) if sprite_doc is not None else ["not a sprite document"]
        if problems:
            try:
                os.remove(dest)
            except OSError:
                pass
            return "Error: invalid sprite document: " + "; ".join(problems[:5])

    # Package bundles likewise: a manifest that does not validate never lands.
    if is_package_bundle:
        from packages.manifest import ManifestError, read_manifest, validate_manifest

        try:
            problems = validate_manifest(read_manifest(Path(dest)))
        except (ManifestError, OSError) as exc:
            problems = [str(exc)]
        if problems:
            shutil.rmtree(dest, ignore_errors=True)
            return "Error: invalid package: " + "; ".join(problems[:5])

    # Get dimensions. SVG is text, so PIL cannot open it — and it must land
    # sanitized like every other SVG ingest path. Rewriting here, before the
    # size and hash below, keeps the record describing the stored bytes.
    width, height = 0, 0
    if ext == "svg":
        from utils.svg_doc import DEFAULT_SIZE, prepare_text, read_svg_file
        try:
            clean, doc = prepare_text(read_svg_file(dest))
            Path(dest).write_text(clean, encoding="utf-8")
            width, height = doc.width, doc.height
        except Exception as e:
            log.warning(f"Failed to normalize SVG {dest}: {e}")
            width, height = DEFAULT_SIZE, DEFAULT_SIZE
    elif not is_bundle:
        try:
            from utils.image_ops import open_oriented
            with open_oriented(dest) as img:
                width, height = img.size
        except Exception:
            pass

    # Create MediaItem
    if is_bundle:
        index_path = Path(dest) / ("index.html" if is_layout_bundle else "stimma-package.json")
        file_size = index_path.stat().st_size if index_path.exists() else 0
        file_hash = _compute_file_hash(index_path) if index_path.exists() else ""
    else:
        file_size = os.path.getsize(dest)
        file_hash = _compute_file_hash(Path(dest))
    megapixels = (width * height) / 1_000_000 if width and height else 0.0

    # Determine if this is non-visual media (audio, text, structured types)
    # Non-visual media should skip AI processing phases (CLIP, face detection, VLM)
    _NON_VISUAL_FORMATS = {'md', 'svg', 'mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg',
                           'stimmaset.json', 'stimmagrid.json', 'stimmasprite.json', 'stimmalayout',
                           'stimmapackage',
                           'txt', 'py', 'js', 'ts', 'json', 'csv', 'tsv', 'zip', 'html', 'css',
                           'yaml', 'yml', 'toml', 'xml', 'sql', 'sh', 'log', 'pdf'}
    is_non_visual = ext in _NON_VISUAL_FORMATS or is_bundle

    # Always stamp the canonical envelope (even for plain code-saved files, which
    # used to land with NULL metadata) so every library item has a uniform shape.
    if provenance:
        provenance_params = dict(provenance.get("parameters") or {})
        seed = provenance_params.pop("seed", None)
        if seed is None:
            seed = provenance.get("seed")
        generation_metadata = dump_generation_metadata(
            task_type=provenance.get("task_type") or "code",
            source=metadata_source,
            tool_id=provenance.get("tool_id"),
            generator=provenance.get("generator"),
            model=provenance.get("model"),
            prompt=provenance.get("prompt") or "",
            negative_prompt=provenance.get("negative_prompt") or "",
            prompt_metadata=provenance.get("prompt_metadata"),
            parameters=build_parameters(
                provenance_params,
                **({"seed": seed} if seed is not None else {}),
            ),
            source_inputs=provenance.get("source_inputs") or [
                {"media_id": mid, "role": "source_image"} for mid in (provenance.get("source_media_ids") or [])
            ],
            lineage_trace=provenance.get("lineage_trace") or [],
        )
    else:
        generation_metadata = dump_generation_metadata(
            task_type="code",
            source=metadata_source,
        )
    from config_version import get_config_version_manager
    media_item = MediaItem(
        file_path=dest,
        file_hash=file_hash,
        file_size=file_size,
        file_format=ext,
        width=width,
        height=height,
        megapixels=megapixels,
        metadata_status="completed",
        metadata_processed_at=datetime.utcnow(),
        metadata_config_version=get_config_version_manager().get_version('metadata'),
        clip_status="skipped" if is_non_visual else None,
        face_detection_status="skipped" if is_non_visual else None,
        created_date=datetime.utcnow(),
        modified_date=datetime.utcnow(),
        indexed_date=datetime.utcnow(),
        tool_id=provenance.get("tool_id") if provenance else None,
        generation_metadata=generation_metadata,
        raw_metadata=(
            json.dumps(sprite_doc) if sprite_doc is not None
            else (Path(dest) / "stimma-package.json").read_text(encoding="utf-8") if is_package_bundle
            else None
        ),
    )
    from database import StorageObject
    from storage_service import (
        _staged_object_keys_var,
        media_compatibility_path,
        object_key_for_hash,
        object_path,
    )

    profile_id = get_current_profile()
    tracked_managed_keys: set[str] = set()
    tracker_token = _staged_object_keys_var.set(tracked_managed_keys)
    try:
        try:
            session.add(media_item)
            await session.flush()  # Get the ID
            if metadata_source == "agent_v2_tool_input":
                from agent_media_retention import retain_call_input
                await retain_call_input(session, media_item.id)
            elif chat_id is not None and not materialize_asset:
                from agent_media_retention import retain_chat_draft
                await retain_chat_draft(session, media_item.id, chat_id)

            effective_project_id = project_id or infer_project_id_from_workspace_path(workspace_dir)

            from utils.lineage import record_lineage_from_inputs, propagate_tool_lineage

            source_inputs = json.loads(generation_metadata).get("source_inputs") or []
            await record_lineage_from_inputs(session, media_item.id, source_inputs,
                                             (provenance or {}).get("task_type") or "code")

            inspired_ids: List[int] = []
            if isinstance(inspired_by, int):
                inspired_ids = [inspired_by]
            elif isinstance(inspired_by, list):
                inspired_ids = [value for value in inspired_by if isinstance(value, int)]

            start_idx = len(source_inputs)
            for offset, source_media_id in enumerate(inspired_ids):
                session.add(MediaLineage(
                    media_id=media_item.id,
                    source_media_id=source_media_id,
                    source_order=start_idx + offset,
                    task_type=provenance.get("task_type") if provenance else "inspired",
                    relationship_type="inspired",
                ))

            await propagate_tool_lineage(
                session, media_item.id, [s["media_id"] for s in source_inputs if s.get("media_id")],
                own_tool_id=provenance.get("tool_id") if provenance else None,
            )

            from storage_service import stage_managed_media
            await stage_managed_media(
                session,
                media=media_item,
                profile_id=profile_id,
                remove_source=True,
            )

            # Staging copied only the render. Resolve the hash-bound portable manifest
            # beside the original workspace file while its companion paths still exist.
            if not is_bundle and source_bytes is None:
                from media_sidecars import import_portable_manifest
                await import_portable_manifest(session, media=media_item, source=source,
                                               profile_id=profile_id)

            if before_commit is not None:
                await before_commit(session, media_item)

            asset_id = None
            revision_id = None
            if materialize_asset:
                from asset_association_service import (
                    attach_asset_to_project,
                    set_asset_tag,
                )
                from asset_service import create_asset_from_media
                if sprite_doc is not None:
                    from container_service import create_container_asset_from_media
                    from sprite_document import sprite_member_specs

                    asset = await create_container_asset_from_media(
                        session,
                        media_id=media_item.id,
                        container_type="sprite",
                        members=await sprite_member_specs(session, sprite_doc),
                        title=sprite_doc.get("title"),
                        origin_type="library_save",
                        idempotency_key=f"library-save:media:{media_item.id}",
                    )
                elif ext == "stimmapackage":
                    from packages.bundle import create_package_asset

                    asset = await create_package_asset(session, media=media_item, origin_type="library_save")
                else:
                    asset = await create_asset_from_media(
                        session,
                        media_id=media_item.id,
                        origin_type="library_save",
                        idempotency_key=f"library-save:media:{media_item.id}",
                    )
                if effective_project_id is not None:
                    await attach_asset_to_project(session, effective_project_id, asset.id)
                if save_tags:
                    for tag_id in await _resolve_or_create_tags(session, save_tags):
                        await set_asset_tag(
                            session, asset_id=asset.id, tag_id=tag_id, add=True
                        )
                asset_id = asset.id
                revision_id = asset.current_revision_id
            elif effective_project_id is not None:
                # Contextual output (show, auto-save) stays bare Media for now; stage
                # the project so it lands there whenever it becomes an Asset.
                from project_service import attach_media_to_project
                await attach_media_to_project(session, effective_project_id, media_item.id)

            await session.commit()
        except BaseException:
            media_id_for_cleanup = media_item.id
            orig_name_for_cleanup = media_item.original_filename or Path(dest).name
            candidate_keys = set(tracked_managed_keys)
            for h in (file_hash, media_item.file_hash):
                if h:
                    candidate_keys.add(object_key_for_hash(h))
            for obj in list(session.identity_map.values()) + list(session.new):
                if isinstance(obj, StorageObject) and obj.kind == "managed" and obj.object_key:
                    candidate_keys.add(obj.object_key)

            try:
                await asyncio.shield(session.rollback())
            except Exception:
                pass

            # Check whether a queued commit actually completed before removing compatibility/CAS artifacts.
            media_committed = False
            if media_id_for_cleanup is not None:
                try:
                    media_committed = (
                        await asyncio.shield(
                            session.scalar(
                                select(MediaItem.id).where(MediaItem.id == media_id_for_cleanup).limit(1)
                            )
                        )
                    ) is not None
                except Exception:
                    media_committed = True

            if not media_committed:
                try:
                    if is_bundle:
                        shutil.rmtree(dest, ignore_errors=True)
                    elif os.path.exists(dest):
                        os.remove(dest)
                except OSError:
                    pass

                if media_id_for_cleanup is not None:
                    try:
                        compat = media_compatibility_path(profile_id, media_id_for_cleanup, orig_name_for_cleanup)
                        if compat.is_dir() and not compat.is_symlink():
                            shutil.rmtree(compat, ignore_errors=True)
                        else:
                            compat.unlink(missing_ok=True)
                        Path(f"{compat}.stimmaedit.json").unlink(missing_ok=True)
                    except OSError:
                        pass

                for key in candidate_keys:
                    try:
                        still_referenced = await asyncio.shield(
                            session.scalar(
                                select(StorageObject.id)
                                .where(StorageObject.kind == "managed", StorageObject.object_key == key)
                                .limit(1)
                            )
                        )
                    except Exception:
                        continue
                    if still_referenced is None:
                        try:
                            obj_p = object_path(profile_id, key)
                            if obj_p.is_dir() and not obj_p.is_symlink():
                                shutil.rmtree(obj_p, ignore_errors=True)
                            else:
                                obj_p.unlink(missing_ok=True)
                        except OSError:
                            pass
            raise
    finally:
        _staged_object_keys_var.reset(tracker_token)

    if source_bytes is None and not is_package_bundle and workspace_dir is not None:
        from ..file_sources import note_saved_as, source_key
        await asyncio.to_thread(
            lambda: note_saved_as(workspace_dir, source_key(workspace_dir, source), media_item.id, source))

    if media_item.storage_object_id is not None:
        try:
            from storage_service import cleanup_staged_source
            await cleanup_staged_source(session, media_id=media_item.id)
        except Exception as exc:
            log.warning(f"[library] Deferred managed source cleanup: {type(exc).__name__}")

    # Broadcast update
    try:
        from utils.websocket import broadcast_media_updated, ws_manager
        await broadcast_media_updated(media_item, ["created"], session)
        if asset_id is not None:
            await ws_manager.broadcast("asset_created", {
                "asset_id": asset_id,
                "media_id": media_item.id,
                "revision_id": revision_id,
            })
    except Exception as e:
        log.warning(f"[library] Failed to broadcast media update: {e}")

    # Signal ingestion worker for background processing (CLIP, face detection, etc.)
    if not is_non_visual:
        try:
            from core.app import get_process_pending_event
            import threading
            process_pending_event = get_process_pending_event()
            if process_pending_event:
                def signal_ingestion():
                    try:
                        process_pending_event.set()
                    except Exception as e:
                        log.warning(f"[library] Failed to signal ingestion worker: {e}")
                thread = threading.Thread(target=signal_ingestion, daemon=True)
                thread.start()
        except Exception as e:
            log.warning(f"[library] Failed to signal ingestion worker: {e}")

    return json.dumps({
        "media_id": media_item.id,
        "asset_id": asset_id,
        "filename": os.path.basename(dest),
    })


async def resolve_or_import_input_file(
    session: AsyncSession,
    abs_path: str,
    workspace_dir: Optional[Path],
    project_id: Optional[int] = None,
) -> Optional[int]:
    """Resolve an on-disk generation input to a library media id, importing if needed.

    A workspace/temp file passed as a tool input must end up referenced by a
    durable library item — an ephemeral workspace path recorded in
    source_inputs renders as "Unavailable" in lineage and disappears from the
    lineage tree. Dedupes by exact path, then content hash, so repeated use of
    the same file (or a file already saved via library.save) reuses one item.

    Returns the media id, or None if the import failed.
    """
    from agent_media_retention import retain_call_input

    # Serialize lookup/creation with other callers and final-owner release.
    await session.execute(update(MediaItem).where(MediaItem.id == -1).values(id=MediaItem.id))
    available = select(MediaItem).where(
        MediaItem.deleted_at.is_(None), MediaItem.deletion_pending_at.is_(None),
    ).order_by(MediaItem.id.desc()).limit(1)
    existing = await session.scalar(available.where(
        MediaItem.file_path == abs_path,
        (MediaItem.file_unavailable == False) | MediaItem.file_unavailable.is_(None),
    ))
    if existing is None:
        from ..file_sources import library_ids_by_hash
        digest = _compute_file_hash(Path(abs_path))
        found = (await library_ids_by_hash(session, [digest])).get(digest)
        existing = await session.get(MediaItem, found) if found is not None else None
    if existing is not None:
        if (_parse_generation_metadata(existing) or {}).get("source") == "agent_v2_tool_input":
            await retain_call_input(session, existing.id)
            await session.commit()
        return existing.id

    from ..file_sources import sources_for_file
    result = await save_workspace_file(
        session,
        abs_path,
        workspace_dir,
        save_tags=None,
        # A file the code made from library media keeps that history, so the
        # tool's result stays connected to it. Anything else is an import.
        provenance=None if await sources_for_file(session, workspace_dir, Path(abs_path)) else {"task_type": "imported"},
        project_id=project_id,
        metadata_source="agent_v2_tool_input",
    )
    try:
        media_id = json.loads(result).get("media_id")
    except (json.JSONDecodeError, AttributeError):
        media_id = None
    if not media_id:
        log.warning(f"[library] Implicit import of tool input '{abs_path}' failed: {result}")
        return None
    return media_id


async def _get(
    session: AsyncSession,
    media_id: Optional[int],
    workspace_dir: Optional[Path],
) -> str:
    return await get_media_for_workspace(session, media_id, workspace_dir)


async def _save(
    session: AsyncSession,
    path: Optional[str],
    workspace_dir: Optional[Path],
    save_tags: Optional[List[str]],
    project_id: Optional[int] = None,
    sources: Optional[List[int]] = None,
) -> str:
    note = None
    if path and workspace_dir and not sources:
        from ..file_sources import unrecorded_note
        note = await unrecorded_note(session, workspace_dir, _normalize_source_path(path, workspace_dir))
    saved = await save_workspace_file(
        session,
        path,
        workspace_dir,
        save_tags,
        project_id=project_id,
        materialize_asset=True,
        sources=sources,
    )
    return saved if note is None or saved.startswith("Error:") else json.dumps({**json.loads(saved), "note": note})


async def _generation_params(session: AsyncSession, media_id: Optional[int]) -> str:
    try:
        params = await fetch_generation_params(session, media_id)
    except ValueError as e:
        return f"Error: {e}"
    payload: Dict[str, Any] = {"params": params}
    if "tool_id" not in params:
        payload["note"] = (
            "No generating tool was recorded for this item (imported/external image), "
            "so it cannot be reproduced directly — pick a tool from .stimma/tools and write the call yourself."
        )
    return json.dumps(payload, default=str)


async def _tag(
    session: AsyncSession,
    asset_id: Optional[int],
    asset_ids: Optional[List[int]],
    media_id: Optional[int],
    media_ids: Optional[List[int]],
    tags: Optional[List[str]],
    operation: str,
) -> str:
    from asset_association_service import set_asset_tag
    from utils.websocket import ws_manager

    if operation == "list":
        # List all available tags
        result = await session.execute(select(Tag).order_by(Tag.tag_text))
        all_tags = result.scalars().all()
        return json.dumps([{"id": t.id, "name": t.tag_text} for t in all_tags])

    if not tags:
        return "Error: tags list is required for tag action"

    ids, resolution_error = await _resolve_org_asset_ids(
        session, asset_id, asset_ids, media_id, media_ids
    )
    if resolution_error:
        return resolution_error
    if not ids:
        return "Error: pass asset_id/asset_ids or media_id/media_ids to target an item for the tag action"

    tag_ids = await _resolve_or_create_tags(session, tags)

    if operation == "add":
        added = 0
        for aid in ids:
            for tid in tag_ids:
                if await set_asset_tag(
                    session, asset_id=aid, tag_id=tid, add=True
                ):
                    added += 1
        await session.commit()
        from asset_association_service import broadcast_asset_organization_updated
        await broadcast_asset_organization_updated(
            session, ids, ws_manager, fields=("tags", "expires_at")
        )
        return json.dumps({"status": "ok", "added": added, "tags": tags})

    elif operation == "remove":
        removed = 0
        for aid in ids:
            for tid in tag_ids:
                if await set_asset_tag(
                    session, asset_id=aid, tag_id=tid, add=False
                ):
                    removed += 1
        await session.commit()
        from asset_association_service import broadcast_asset_organization_updated
        await broadcast_asset_organization_updated(
            session, ids, ws_manager, fields=("tags",)
        )
        return json.dumps({"status": "ok", "removed": removed, "tags": tags})

    return f"Error: Unknown operation '{operation}'. Use: add, remove, list"


async def _marker(
    session: AsyncSession,
    asset_id: Optional[int],
    asset_ids: Optional[List[int]],
    media_id: Optional[int],
    media_ids: Optional[List[int]],
    marker_name: Optional[str],
    operation: str,
) -> str:
    from asset_association_service import set_asset_marker
    from utils.websocket import ws_manager

    if operation == "list":
        # List all available markers
        result = await session.execute(select(Marker).order_by(Marker.name))
        all_markers = result.scalars().all()
        return json.dumps([m.to_dict() for m in all_markers])

    if not marker_name:
        return "Error: marker_name is required for marker action"

    # Resolve marker by name
    result = await session.execute(
        select(Marker).where(Marker.name == marker_name)
    )
    marker = result.scalar_one_or_none()
    if not marker:
        # Try case-insensitive
        result = await session.execute(
            select(Marker).where(Marker.name.ilike(marker_name))
        )
        marker = result.scalar_one_or_none()
    if not marker:
        available = (
            await session.execute(select(Marker.name).order_by(Marker.name))
        ).scalars().all()
        names = ", ".join(available) if available else "(none defined)"
        return (
            f"Error: Marker '{marker_name}' not found. Markers are a fixed set — "
            f"available names: {names}. Pick one of these; new marker names cannot be created."
        )

    ids, resolution_error = await _resolve_org_asset_ids(
        session, asset_id, asset_ids, media_id, media_ids
    )
    if resolution_error:
        return resolution_error
    if not ids:
        return "Error: pass asset_id/asset_ids or media_id/media_ids to target an item for the marker action"

    from asset_association_service import broadcast_asset_organization_updated

    if operation == "add":
        added = 0
        for aid in ids:
            if await set_asset_marker(
                session, asset_id=aid, marker_id=marker.id, add=True
            ):
                added += 1
        await session.commit()
        await broadcast_asset_organization_updated(
            session, ids, ws_manager, fields=("markers", "expires_at")
        )
        return json.dumps({"status": "ok", "added": added, "marker": marker_name})

    elif operation == "remove":
        removed = 0
        for aid in ids:
            if await set_asset_marker(
                session, asset_id=aid, marker_id=marker.id, add=False
            ):
                removed += 1
        await session.commit()
        await broadcast_asset_organization_updated(session, ids, ws_manager)
        return json.dumps({"status": "ok", "removed": removed, "marker": marker_name})

    return f"Error: Unknown operation '{operation}'. Use: add, remove, list"


async def _collection(
    session: AsyncSession,
    asset_id: Optional[int],
    asset_ids: Optional[List[int]],
    media_id: Optional[int],
    media_ids: Optional[List[int]],
    collection_name: Optional[str],
    collection_id: Optional[int],
    section_name: Optional[str],
    section_id: Optional[int],
    operation: str,
    project_id: Optional[int] = None,
) -> str:
    from utils.websocket import ws_manager

    if operation == "list":
        q = select(Collection).where(Collection.deleted_at.is_(None))
        if project_id is not None:
            q = q.where(Collection.project_id == project_id)
        result = await session.execute(q.order_by(Collection.updated_at.desc()))
        collections = result.scalars().all()
        return json.dumps([b.to_dict() for b in collections])

    if operation == "create":
        if not collection_name:
            return "Error: collection_name is required to create a collection"
        collection = Collection(name=collection_name, project_id=project_id)
        session.add(collection)
        await session.flush()
        session.add(CollectionSection(collection_id=collection.id, name=None, is_default=True, display_order=0))
        await session.commit()
        await session.refresh(collection)
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_created", {"collection": collection_payload})
        return json.dumps({"status": "ok", "collection": collection_payload})

    collection = None
    if collection_id:
        result = await session.execute(
            select(Collection).where(
                Collection.id == collection_id,
                Collection.deleted_at.is_(None),
            )
        )
        collection = result.scalar_one_or_none()
        if (
            collection is not None
            and project_id is not None
            and collection.project_id != project_id
        ):
            return "Error: Collection does not belong to the current project"
    elif collection_name:
        collection_query = select(Collection).where(
                Collection.name == collection_name,
                Collection.deleted_at.is_(None),
            )
        collection_query = collection_query.where(
            Collection.project_id == project_id
            if project_id is not None
            else Collection.project_id.is_(None)
        )
        matches = list(await session.scalars(collection_query.limit(2)))
        if len(matches) > 1:
            return "Error: Collection name is ambiguous; use collection_id"
        collection = matches[0] if matches else None

    if not collection and collection_name and operation == "add":
        # Auto-create collection on add when collection_name is given but doesn't exist
        collection = Collection(name=collection_name, project_id=project_id)
        session.add(collection)
        await session.flush()
        session.add(CollectionSection(collection_id=collection.id, name=None, is_default=True, display_order=0))
        await session.commit()
        await session.refresh(collection)
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_created", {"collection": collection_payload})

    if not collection:
        return "Error: Collection not found. Use operation='list' to see available collections, or operation='create' to make one."

    default_section_result = await session.execute(
        select(CollectionSection).where(
            CollectionSection.collection_id == collection.id,
            CollectionSection.is_default.is_(True),
            CollectionSection.deleted_at.is_(None),
        )
    )
    default_section = default_section_result.scalar_one_or_none()
    if not default_section:
        default_section = CollectionSection(collection_id=collection.id, name=None, is_default=True, display_order=0)
        session.add(default_section)
        await session.flush()

    if operation == "delete":
        collection.deleted_at = datetime.utcnow()
        await session.commit()
        await ws_manager.broadcast("collection_deleted", {"collection_id": collection.id})
        return json.dumps({"status": "ok", "deleted": collection.name})

    if operation == "rename":
        if not collection_name:
            return "Error: collection_name is required for rename (the new name)"
        old_name = collection.name
        collection.name = collection_name
        await session.commit()
        await session.refresh(collection)
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_updated", {"collection": collection_payload})
        return json.dumps({"status": "ok", "old_name": old_name, "new_name": collection.name, "collection": collection_payload})

    if operation == "create_section":
        max_order = await session.scalar(
            select(func.coalesce(func.max(CollectionSection.display_order), -1)).where(
                CollectionSection.collection_id == collection.id,
                CollectionSection.deleted_at.is_(None),
            )
        )
        section = CollectionSection(
            collection_id=collection.id,
            name=section_name,
            is_default=False,
            display_order=(max_order or -1) + 1,
        )
        session.add(section)
        await session.commit()
        return json.dumps({"status": "ok", "section": section.to_dict()})

    section = None
    if section_id:
        result = await session.execute(
            select(CollectionSection).where(
                CollectionSection.id == section_id,
                CollectionSection.collection_id == collection.id,
                CollectionSection.deleted_at.is_(None),
            )
        )
        section = result.scalar_one_or_none()
    elif section_name:
        result = await session.execute(
            select(CollectionSection).where(
                CollectionSection.collection_id == collection.id,
                CollectionSection.name == section_name,
                CollectionSection.deleted_at.is_(None),
            )
        )
        section = result.scalar_one_or_none()

    if operation == "contents":
        result = await session.execute(
            select(Asset, MediaItem, CollectionSection.name)
            .join(CollectionAssetItem, CollectionAssetItem.asset_id == Asset.id)
            .join(CollectionSection, CollectionSection.id == CollectionAssetItem.collection_section_id)
            .join(AssetRevision, AssetRevision.id == Asset.current_revision_id)
            .join(MediaItem, MediaItem.id == AssetRevision.primary_media_id)
            .where(
                CollectionSection.collection_id == collection.id,
                CollectionSection.deleted_at.is_(None),
                CollectionAssetItem.deleted_at.is_(None),
                Asset.state == "active",
                Asset.deleted_at.is_(None),
                MediaItem.deleted_at.is_(None),
            )
            .order_by(
                CollectionSection.display_order.asc(),
                CollectionAssetItem.display_order.asc(),
            )
        )
        rows = result.all()
        if not rows:
            return json.dumps({"collection": collection.name, "items": [], "count": 0})
        summaries = []
        for asset, item, resolved_section_name in rows:
            summary = _media_summary(item, asset.id)
            summary["section_name"] = resolved_section_name
            summaries.append(summary)
        return json.dumps({"collection": collection.name, "items": summaries, "count": len(summaries)})

    if operation == "rename_section":
        if not section:
            return "Error: Section not found"
        section.name = section_name
        section.updated_at = datetime.utcnow()
        await session.commit()
        return json.dumps({"status": "ok", "section": section.to_dict()})

    if operation == "delete_section":
        if not section or section.is_default:
            return "Error: Section not found or cannot delete default section"
        section.deleted_at = datetime.utcnow()
        await session.execute(delete(CollectionItem).where(CollectionItem.collection_section_id == section.id))
        await session.execute(
            update(CollectionAssetItem)
            .where(
                CollectionAssetItem.collection_section_id == section.id,
                CollectionAssetItem.deleted_at.is_(None),
            )
            .values(deleted_at=datetime.utcnow())
        )
        await session.commit()
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_items_changed", {"collection_id": collection.id, "collection": collection_payload})
        await ws_manager.broadcast("collection_updated", {"collection": collection_payload})
        return json.dumps({"status": "ok", "section_id": section.id})

    if operation == "set_collapsed":
        if not section:
            return "Error: Section not found"
        section.is_collapsed = True
        section.updated_at = datetime.utcnow()
        await session.commit()
        return json.dumps({"status": "ok", "section": section.to_dict()})

    ids, resolution_error = await _resolve_org_asset_ids(
        session, asset_id, asset_ids, media_id, media_ids
    )
    if resolution_error:
        return resolution_error
    if not ids:
        return "Error: pass asset_id/asset_ids or media_id/media_ids to target an item for collection add/remove/move"

    if operation == "move":
        if not section:
            return "Error: section_name or section_id is required for move (the destination section)"
        target_section = section
        # Remove from any section in this collection, then add to target
        all_section_ids_result = await session.execute(
            select(CollectionSection.id).where(
                CollectionSection.collection_id == collection.id,
                CollectionSection.deleted_at.is_(None),
            )
        )
        all_section_ids = [row[0] for row in all_section_ids_result.all()]
        for aid in ids:
            await session.execute(
                update(CollectionAssetItem).where(
                    CollectionAssetItem.asset_id == aid,
                    CollectionAssetItem.collection_section_id.in_(all_section_ids),
                    CollectionAssetItem.deleted_at.is_(None),
                ).values(deleted_at=datetime.utcnow())
            )
        max_order = await session.scalar(
            select(func.coalesce(func.max(CollectionAssetItem.display_order), -1)).where(
                CollectionAssetItem.collection_section_id == target_section.id,
                CollectionAssetItem.deleted_at.is_(None),
            )
        )
        next_order = (max_order or -1) + 1
        from asset_association_service import attach_asset_to_collection_section
        for aid in ids:
            _, was_added = await attach_asset_to_collection_section(
                session,
                collection=collection,
                section_id=target_section.id,
                asset_id=aid,
                display_order=next_order,
            )
            if was_added:
                next_order += 1
        collection.updated_at = datetime.utcnow()
        await session.commit()
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_items_changed", {"collection_id": collection.id, "collection": collection_payload})
        await ws_manager.broadcast("collection_updated", {"collection": collection_payload})
        if collection.project_id is not None:
            from project_service import broadcast_project_assets_changed_for_assets
            await broadcast_project_assets_changed_for_assets(
                session, collection.project_id, ids, action="added"
            )
        return json.dumps({"status": "ok", "moved": len(ids), "to_section": target_section.name or "(default)", "collection": collection.name})

    if operation == "add":
        added = 0
        target_section = section or default_section
        max_order = await session.scalar(
            select(func.coalesce(func.max(CollectionAssetItem.display_order), -1)).where(
                CollectionAssetItem.collection_section_id == target_section.id,
                CollectionAssetItem.deleted_at.is_(None),
            )
        )
        next_order = (max_order or -1) + 1
        from asset_association_service import attach_asset_to_collection_section
        for aid in ids:
            _, was_added = await attach_asset_to_collection_section(
                session,
                collection=collection,
                section_id=target_section.id,
                asset_id=aid,
                display_order=next_order,
            )
            if was_added:
                added += 1
                next_order += 1

        collection.updated_at = datetime.utcnow()
        await session.commit()
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_items_changed", {"collection_id": collection.id, "collection": collection_payload})
        await ws_manager.broadcast("collection_updated", {"collection": collection_payload})
        if collection.project_id is not None:
            from project_service import broadcast_project_assets_changed_for_assets
            await broadcast_project_assets_changed_for_assets(
                session, collection.project_id, ids, action="added"
            )
        return json.dumps({"status": "ok", "added": added, "collection": collection.name})

    elif operation == "remove":
        removed = 0
        target_section = section
        for aid in ids:
            if target_section:
                result = await session.execute(
                    update(CollectionAssetItem).where(
                        CollectionAssetItem.asset_id == aid,
                        CollectionAssetItem.collection_section_id == target_section.id,
                        CollectionAssetItem.deleted_at.is_(None),
                    ).values(deleted_at=datetime.utcnow())
                )
                removed += result.rowcount
            else:
                result = await session.execute(
                    update(CollectionAssetItem).where(
                        CollectionAssetItem.asset_id == aid,
                        CollectionAssetItem.deleted_at.is_(None),
                        CollectionAssetItem.collection_section_id.in_(
                            select(CollectionSection.id).where(
                                CollectionSection.collection_id == collection.id
                            )
                        ),
                    ).values(deleted_at=datetime.utcnow())
                )
                removed += result.rowcount

        collection.updated_at = datetime.utcnow()
        await session.commit()
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_items_changed", {"collection_id": collection.id, "collection": collection_payload})
        await ws_manager.broadcast("collection_updated", {"collection": collection_payload})
        return json.dumps({"status": "ok", "removed": removed, "collection": collection.name})

    return f"Error: Unknown operation '{operation}'. Use: add, remove, move, list, create, delete, rename, contents, create_section, rename_section, delete_section, set_collapsed"



PROJECT_OPERATIONS = "list, create, rename, add, remove, move_chat"


def _project_summary(project: Project) -> Dict[str, Any]:
    return {"project_id": project.id, "name": project.name or "Untitled"}


async def _project(
    session: AsyncSession,
    *,
    operation: str,
    asset_id: Optional[int],
    asset_ids: Optional[List[int]],
    media_id: Optional[int],
    media_ids: Optional[List[int]],
    collection_name: Optional[str],
    collection_id: Optional[int],
    project_name: Optional[str],
    target_project_id: Optional[int],
    chat_id: Optional[int],
    current_project_id: Optional[int],
) -> str:
    """Create projects and put Assets, collections and this chat into them."""
    from utils.websocket import ws_manager
    from routes.projects import _serialize_project

    if operation not in {"list", "create", "rename", "add", "remove", "move_chat"}:
        return f"Error: Unknown operation '{operation}'. Use: {PROJECT_OPERATIONS}"

    if operation == "list":
        projects = (await session.scalars(
            select(Project)
            .where(Project.deleted_at.is_(None))
            .order_by(Project.updated_at.desc(), Project.id.desc())
        )).all()
        moving_to = None
        if chat_id is not None:
            from ..service import pending_chat_move
            moving_to = pending_chat_move(chat_id)
        return json.dumps({
            "projects": [_project_summary(p) for p in projects],
            "this_chat_project_id": current_project_id,
            **({"this_chat_moving_to_project_id": moving_to} if moving_to else {}),
        })

    if operation == "create":
        name = (project_name or "").strip()
        project = Project(name=name)
        session.add(project)
        await session.flush()
        from project_service import initialize_project_root
        await initialize_project_root(session, project)
        await session.commit()
        await session.refresh(project)
        try:
            from object_hash import salted_hash
            from telemetry import get_telemetry_client
            get_telemetry_client().track("project_created", {
                "projectHash": salted_hash(f"project:{project.id}"),
            }, category="organize")
        except Exception:  # noqa: BLE001 - telemetry is best effort
            pass
        payload = (await _serialize_project(project, session)).model_dump()
        await ws_manager.broadcast("project_created", {"project": payload})
        return json.dumps({"status": "ok", "project": _project_summary(project)})

    # Every other operation works on one existing project.
    project = None
    if target_project_id is not None:
        project = await session.scalar(
            select(Project).where(Project.id == target_project_id, Project.deleted_at.is_(None))
        )
    elif project_name and project_name.strip():
        matches = list(await session.scalars(
            select(Project)
            .where(Project.name == project_name.strip(), Project.deleted_at.is_(None))
            .limit(2)
        ))
        if len(matches) > 1:
            return "Error: More than one project has that name; use target_project_id"
        project = matches[0] if matches else None
    else:
        return "Error: Say which project with target_project_id (or project_name). Use operation='list' to see them."
    if project is None:
        return "Error: Project not found. Use operation='list' to see projects, or operation='create' to make one."

    if operation == "rename":
        new_name = (project_name or "").strip()
        if not new_name or target_project_id is None:
            return "Error: rename needs target_project_id and the new project_name"
        old_name = project.name
        project.name = new_name
        project.updated_at = datetime.utcnow()
        await session.commit()
        await session.refresh(project)
        payload = (await _serialize_project(project, session)).model_dump()
        await ws_manager.broadcast("project_updated", {"project": payload})
        return json.dumps({"status": "ok", "old_name": old_name, "project": _project_summary(project)})

    if operation == "move_chat":
        if chat_id is None:
            return "Error: There is no chat to move"
        from database import Chat
        from ..service import request_chat_move
        chat = await session.get(Chat, chat_id)
        if chat is None:
            return "Error: There is no chat to move"
        if chat.flow_id is not None:
            return "Error: This chat belongs to a flow; move the flow instead"
        if chat.project_id == project.id:
            request_chat_move(chat_id, None)
            return json.dumps({"status": "ok", "chat_moved": False, "note": "This chat is already in that project.",
                               "project": _project_summary(project)})
        from .. import background as bg
        running = [run.id for run in bg.list_runs(chat_id, include_finished=False)]
        if running:
            return (
                "Error: This chat can't move while background work is running "
                f"({', '.join(running)}). Wait for it to finish, then try again."
            )
        request_chat_move(chat_id, project.id)
        return json.dumps({
            "status": "ok",
            "chat_moved": "when_turn_ends",
            "project": _project_summary(project),
            "note": (
                "This chat, its files and its history move into the project as soon as you finish this turn. "
                "Until then your workspace stays where it is; new chat results join the project from your next turn."
            ),
        })

    # add / remove: Assets and (for add) whole collections.
    ids, error = await _resolve_org_asset_ids(session, asset_id, asset_ids, media_id, media_ids)
    if error:
        return error
    collection = None
    if collection_id is not None or collection_name:
        if operation != "add":
            return "Error: remove takes Assets only; to take a collection out, use the collection action"
        collection_query = select(Collection).where(Collection.deleted_at.is_(None))
        if collection_id is not None:
            collection_query = collection_query.where(Collection.id == collection_id)
        else:
            collection_query = collection_query.where(
                Collection.name == collection_name,
                Collection.project_id == current_project_id
                if current_project_id is not None
                else Collection.project_id.is_(None),
            )
        matches = list(await session.scalars(collection_query.limit(2)))
        if len(matches) > 1:
            return "Error: Collection name is ambiguous; use collection_id"
        if not matches:
            return "Error: Collection not found. Use library(action='collection', operation='list') to see collections."
        collection = matches[0]
    if not ids and collection is None:
        return "Error: pass asset_ids/media_ids (or, to add, collection_id/collection_name) to say what goes in the project"

    from asset_association_service import attach_asset_to_project, detach_asset_from_project
    from project_service import broadcast_project_assets_changed_for_assets

    if operation == "remove":
        removed = [aid for aid in ids if await detach_asset_from_project(session, project.id, aid)]
        await session.commit()
        await broadcast_project_assets_changed_for_assets(session, project.id, removed, action="removed")
        return json.dumps({"status": "ok", "removed": len(removed), "project": _project_summary(project)})

    collection_payload = None
    if collection is not None and collection.project_id != project.id:
        from routes.collections import _attach_assets_to_collection_project, _collection_asset_ids
        collection.project_id = project.id
        collection.updated_at = datetime.utcnow()
        # A collection moving into a project brings its Assets with it.
        ids = list(dict.fromkeys(ids + await _attach_assets_to_collection_project(
            session, collection, await _collection_asset_ids(session, collection.id)
        )))
    for aid in ids:
        await attach_asset_to_project(session, project.id, aid)
    project.updated_at = datetime.utcnow()
    await session.commit()
    if collection is not None:
        collection_payload = (await serialize_collection(collection, session)).model_dump()
        await ws_manager.broadcast("collection_updated", {"collection": collection_payload})
    await broadcast_project_assets_changed_for_assets(session, project.id, ids, action="added")
    result: Dict[str, Any] = {"status": "ok", "added_assets": len(ids), "project": _project_summary(project)}
    if collection is not None:
        result["collection"] = {"collection_id": collection.id, "name": collection.name}
    return json.dumps(result)


def _collect_media_ids(
    media_id: Optional[int], media_ids: Optional[List[int]]
) -> List[int]:
    """Merge single media_id and media_ids list into a deduplicated list."""
    ids = []
    if media_id:
        ids.append(media_id)
    if media_ids:
        ids.extend(media_ids)
    return list(dict.fromkeys(ids))  # dedupe preserving order


async def _resolve_org_asset_ids(
    session: AsyncSession,
    asset_id: Optional[int],
    asset_ids: Optional[List[int]],
    media_id: Optional[int],
    media_ids: Optional[List[int]],
) -> tuple[List[int], str | None]:
    """Resolve organization targets to Asset roots, with bounded legacy fallback."""
    requested_assets = _collect_media_ids(asset_id, asset_ids)
    requested_media = _collect_media_ids(media_id, media_ids)
    if requested_assets and requested_media:
        return [], "Error: Do not mix Asset IDs and Media IDs in one organization action"
    if requested_assets:
        live = set(await session.scalars(
            select(Asset.id).where(
                Asset.id.in_(requested_assets),
                Asset.state == "active",
                Asset.deleted_at.is_(None),
            )
        ))
        missing = [value for value in requested_assets if value not in live]
        if missing:
            return [], f"Error: Asset IDs are unavailable or trashed: {missing}"
        return requested_assets, None

    if not requested_media:
        return [], None
    rows = (
        await session.execute(
            select(AssetRevision.primary_media_id, Asset.id)
            .join(Asset, Asset.id == AssetRevision.asset_id)
            .where(
                AssetRevision.primary_media_id.in_(requested_media),
                AssetRevision.deleted_at.is_(None),
                Asset.state == "active",
                Asset.deleted_at.is_(None),
            )
        )
    ).all()
    by_media = {mid: aid for mid, aid in rows}
    missing = [value for value in requested_media if value not in by_media]
    if missing:
        return [], f"Error: Media IDs do not resolve to live Assets: {missing}"
    return [by_media[mid] for mid in requested_media], None


async def _resolve_tag_ids(session: AsyncSession, tag_names: List[str]) -> List[int]:
    """Resolve tag names to IDs."""
    result = await session.execute(
        select(Tag.id).where(Tag.tag_text.in_(tag_names))
    )
    return [row[0] for row in result.fetchall()]


async def _resolve_or_create_tags(session: AsyncSession, tag_names: List[str]) -> List[int]:
    """Resolve tag names to IDs, creating any that don't exist."""
    tag_ids = []
    for name in tag_names:
        result = await session.execute(
            select(Tag).where(Tag.tag_text == name)
        )
        tag = result.scalar_one_or_none()
        if tag:
            tag_ids.append(tag.id)
        else:
            new_tag = Tag(tag_text=name)
            session.add(new_tag)
            await session.flush()
            tag_ids.append(new_tag.id)
    return tag_ids
