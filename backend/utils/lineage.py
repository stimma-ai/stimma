"""
Lineage tracking utilities for media items.

This module provides centralized functions for recording lineage relationships
between media items. Lineage tracks which source images were used to create
a new media item (e.g., for image-to-image generation, grids, sets, documents).
"""

import json
import logging
import re
from collections.abc import Collection

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from database import MediaItem, MediaLineage, MediaToolLineage
from generation_metadata import IMAGE_PREPARATION_KEYS
from utils.schema_media import coerce_media_ref

log = logging.getLogger(__name__)

_HAS_TRACE = re.compile(r'"lineage_trace"\s*:\s*\[\s*\{')


def decode_metadata(raw) -> dict:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_inherited_lineage_trace(parent_media: MediaItem) -> list[dict]:
    """Store only the immediate parent. An edit never owns a copy of its history."""
    meta = decode_metadata(parent_media.generation_metadata)
    return [{"media_id": parent_media.id, "task_type": meta.get("task_type"), "_lineage_parent": True}]


def _history_step(mid: int, meta: dict, created_date) -> dict:
    """The public history shape, without the parent's own trace or private fields."""
    step = {key: meta.get(key) for key in (
        "task_type", "tool_id", "model", "generator", "prompt", "negative_prompt", "generated_at",
    )}
    step["media_id"] = mid
    params = meta.get("parameters")
    step["parameters"] = dict(params) if isinstance(params, dict) else {}
    if meta.get("seed") is not None:
        step["seed"] = meta["seed"]
        if step["parameters"].get("seed") is None:
            step["parameters"]["seed"] = meta["seed"]
    if not step["negative_prompt"] and "negative_prompt" in step["parameters"]:
        step["negative_prompt"] = step["parameters"].get("negative_prompt")
    if not step["generated_at"] and created_date:
        step["generated_at"] = created_date.isoformat() + "Z"
    if isinstance(meta.get("inspired_by"), dict):
        step["inspired_by"] = meta["inspired_by"]
    step["source_inputs"] = meta["source_inputs"] if isinstance(meta.get("source_inputs"), list) else []
    return step


def _trace(meta: dict) -> list[dict]:
    trace = meta.get("lineage_trace")
    return [entry for entry in trace if isinstance(entry, dict)] if isinstance(trace, list) else []


async def expand_lineage(session: AsyncSession, metadata: dict[int, dict]) -> None:
    """Expand direct references on decoded response copies only.

    Load all requested histories together. UNION visits each parent once even
    in diamonds or cycles. Old snapshots are already complete and stay inline.
    """
    roots = {
        entry["media_id"] for meta in metadata.values() for entry in _trace(meta)
        if entry.get("_lineage_parent") is True and type(entry.get("media_id")) is int
    }
    if not roots:
        return
    ancestors = text("""
        WITH RECURSIVE parents(id) AS (
            SELECT value FROM json_each(:roots)
            UNION
            SELECT json_extract(entry.value, '$.media_id')
            FROM parents p JOIN media_items m ON m.id = p.id,
                 json_each(iif(json_valid(m.generation_metadata), m.generation_metadata, '{}'), '$.lineage_trace') entry
            WHERE m.deletion_pending_at IS NULL AND m.ephemeral_run_id IS NULL
              AND CASE WHEN entry.type = 'object' THEN
                  json_type(entry.value, '$._lineage_parent') = 'true'
                  AND json_type(entry.value, '$.media_id') = 'integer' END
        )
        SELECT id FROM parents
    """)
    rows = await session.execute(
        select(MediaItem.id, MediaItem.generation_metadata, MediaItem.created_date).where(
            MediaItem.id.in_(ancestors.bindparams(roots=json.dumps(list(roots)))),
            MediaItem.deletion_pending_at.is_(None),
            MediaItem.ephemeral_run_id.is_(None),
        )
    )
    parents = {mid: (decode_metadata(raw), date) for mid, raw, date in rows}
    for root, meta in metadata.items():
        trace = _trace(meta)
        if not any(e.get("_lineage_parent") for e in trace):
            continue
        # Postorder, first occurrence wins, just like the former write-time merge.
        history = []
        seen = {root}
        stack = [(entry, False) for entry in reversed(trace)]
        while stack:
            entry, expanded = stack.pop()
            if expanded:
                history.append(entry)
                continue
            mid = coerce_media_ref(entry.get("media_id"))
            if mid is not None:
                if mid in seen:
                    continue
                seen.add(mid)
            if entry.get("_lineage_parent") is not True:
                history.append(entry)
            elif mid not in parents:
                history.append({"deleted": True, "task_type": entry.get("task_type")})
            else:
                parent, date = parents[mid]
                step = _history_step(mid, parent, date)
                # Insert the step after its parents, without recursing in Python.
                stack.append((step, True))
                stack.extend((e, False) for e in reversed(_trace(parent)))
        meta["lineage_trace"] = history


async def expand_media_lineage(session: AsyncSession, items) -> None:
    """Restore the wire format without assigning expanded JSON to ORM objects."""
    pending = []
    metadata = {}
    for item in items:
        raw = item.get("generation_metadata")
        if raw and _HAS_TRACE.search(raw):
            mid = item.get("media_id") or item["id"]
            meta = decode_metadata(raw)
            if meta:
                metadata[mid] = meta
                pending.append((item, mid, '"_lineage_parent"' in raw))
    await expand_lineage(session, metadata)
    remixed = await _fill_remix_sources(session, metadata)
    for item, mid, compact in pending:
        if compact or mid in remixed:
            item["generation_metadata"] = json.dumps(metadata[mid])


async def _fill_remix_sources(session: AsyncSession, metadata: dict[int, dict]) -> set[int]:
    """Older inline snapshots left out what a step was remixed from; the step's own media still says."""
    steps = [
        (root, coerce_media_ref(step.get("media_id")), step)
        for root, meta in metadata.items() for step in _trace(meta) if "inspired_by" not in step
    ]
    ids = {mid for _, mid, _ in steps if mid is not None}
    if not ids:
        return set()
    rows = await session.execute(text("""
        SELECT id, json_extract(generation_metadata, '$.inspired_by') FROM media_items
        WHERE id IN (SELECT value FROM json_each(:ids)) AND deletion_pending_at IS NULL AND ephemeral_run_id IS NULL
          AND generation_metadata LIKE '%"inspired_by"%' AND json_valid(generation_metadata)
    """), {"ids": json.dumps(list(ids))})
    sources = {mid: decode_metadata(raw) for mid, raw in rows if raw}
    changed = set()
    for root, mid, step in steps:
        if sources.get(mid):
            step["inspired_by"] = sources[mid]
            changed.add(root)
    return changed


def scrub_media_parameters(obj, deleted: Collection[int], paths: set[str]) -> bool:
    """Remove explicit input references from requests and older recipes.

    Numeric values are IDs only in media fields. Seeds, weights and other
    tool-specific numbers can legitimately coincide with a deleted ID.
    """
    def matches(value, media_field=False):
        if isinstance(value, dict):
            mid = value.get("media_id") or value.get("mediaId")
            if mid is None and media_field:
                mid = value.get("media", value.get("id"))
            if media_field and isinstance(value.get("media"), str) and value["media"] in paths:
                return True
            path = value.get("path") or value.get("file_path") or value.get("source_path")
            return coerce_media_ref(mid) in deleted or (isinstance(path, str) and path in paths)
        return (isinstance(value, str) and value in paths) or (media_field and coerce_media_ref(value) in deleted)

    changed = False
    # Prepared copies can have completely different paths. Drop the same
    # positions from the input, its IDs and its transforms so a retry never
    # attaches one source's crop or identity to another. Audio IDs are sparse.
    for field, ids, companions in (
        ("input_images", "input_media_ids", IMAGE_PREPARATION_KEYS),
        ("input_videos", "input_video_media_ids", ()),
        ("keyframes", "keyframes_media_ids", ()),
    ):
        values = obj.get(field)
        if not isinstance(values, list) or not values:
            continue
        slots = {k: obj[k] for k in (field, ids, *companions)
                 if isinstance(obj.get(k), list) and len(obj[k]) == len(values)}
        removed = {i for k in (field, ids, "_original_input_paths")
                   for i, v in enumerate(slots.get(k, ())) if matches(v, True)}
        if removed:
            for k, entries in slots.items():
                obj[k] = [v for i, v in enumerate(entries) if i not in removed]
            changed = True
    for key, value in obj.items():
        if isinstance(value, list):
            media_list = key.endswith("_media_ids") or key in (
                "media_ids", "input_images", "input_videos", "input_audios",
                "_original_input_paths", "_batch_input_set_ids", "keyframes",
            )
            kept = [v for v in value if not matches(v, media_list)]
            if len(kept) != len(value):
                obj[key] = kept
                changed = True
            for entry in kept:
                if isinstance(entry, dict):
                    changed |= scrub_media_parameters(entry, deleted, paths)
        elif matches(value, key in ("media_id", "mediaId", "mask", "set_id") or key.endswith("_media_id")):
            obj[key] = None
            changed = True
        elif isinstance(value, dict):
            changed |= scrub_media_parameters(value, deleted, paths)
    return changed


def scrub_lineage(meta: dict, deleted: dict[int, dict], paths: set[str]) -> bool:
    """Tombstone references, including inputs inside historical snapshots.

    When removing a direct parent, carry its earlier steps across the gap so
    a surviving grandparent still appears in history. Walk only the removed
    part of the chain, including when several steps are deleted together.
    """
    changed = False
    visited = set()
    pending = list(reversed(_trace(meta)))
    trace = []
    while pending:
        entry = pending.pop()
        mid = coerce_media_ref(entry.get("media_id"))
        if mid not in deleted:
            trace.append(entry)
            continue
        changed = True
        if entry.get("_lineage_parent") and mid not in visited:
            visited.add(mid)
            pending.append({"deleted": True, "task_type": entry.get("task_type")})
            pending.extend(reversed(_trace(deleted[mid])))
        else:
            trace.append({"deleted": True, "task_type": entry.get("task_type")})
    if changed:
        meta["lineage_trace"] = trace

    for step in [meta, *trace]:
        params = step.get("parameters")
        if isinstance(params, dict):
            changed |= scrub_media_parameters(params, deleted, paths)
        inputs = step.get("source_inputs")
        if isinstance(inputs, list):
            for i, inp in enumerate(inputs):
                if not isinstance(inp, dict):
                    continue
                path = inp.get("file_path")
                if coerce_media_ref(inp.get("media_id")) in deleted or (isinstance(path, str) and path in paths):
                    inputs[i] = {"deleted": True, "role": inp.get("role")}
                    changed = True
        inspired = step.get("inspired_by")
        if isinstance(inspired, dict) and coerce_media_ref(inspired.get("media_id")) in deleted:
            step["inspired_by"] = {"deleted": True}
            changed = True
    return changed


async def existing_media_ids(session: AsyncSession, media_ids) -> set[int]:
    """The ids among ``media_ids`` that still have a Media row.

    A source can be permanently deleted after a job picks it up (or while a
    tool's reference slot still remembers it), so lineage writers keep only the
    sources that still exist instead of failing the finished output.
    """
    ids = {i for i in map(coerce_media_ref, media_ids) if i is not None}
    if not ids:
        return set()
    rows = await session.scalars(select(MediaItem.id).where(
        MediaItem.id.in_(ids), MediaItem.deletion_pending_at.is_(None),
    ))
    return set(rows)


async def record_lineage(
    session: AsyncSession,
    media_id: int,
    source_media_ids: list[int],
    task_type: str,
    relationship_type: str = 'derived',
) -> None:
    """
    Record lineage relationships for a media item.

    This records which source media items were used to create the given output.
    If lineage already exists for this media_id, it is replaced.

    Note: The caller is responsible for committing the session.

    Args:
        session: Database session to use
        media_id: The newly created media item ID
        source_media_ids: List of source media IDs that contributed to this output
        task_type: The task type that created this media (e.g., "grid-creation")
    """
    if not source_media_ids:
        return

    # Delete any existing lineage for this media (handles retries/race conditions)
    await session.execute(
        delete(MediaLineage).where(MediaLineage.media_id == media_id)
    )

    present = await existing_media_ids(session, source_media_ids)
    source_media_ids = [i for i in map(coerce_media_ref, source_media_ids) if i in present]
    for i, source_id in enumerate(source_media_ids):
        lineage = MediaLineage(
            media_id=media_id,
            source_media_id=source_id,
            source_order=i,
            task_type=task_type,
            relationship_type=relationship_type,
        )
        session.add(lineage)

    log.info(f"Added {len(source_media_ids)} lineage entries for media {media_id}")


async def record_lineage_from_inputs(
    session: AsyncSession,
    media_id: int,
    source_inputs: list[dict],
    task_type: str,
    relationship_type: str = 'derived',
) -> None:
    """
    Record lineage relationships from source input dictionaries.

    This variant accepts the source_inputs format used by the generation queue,
    which can include both media_id and file_path for external sources.

    Note: The caller is responsible for committing the session.

    Args:
        session: Database session to use
        media_id: The newly created media item ID
        source_inputs: List of source input dicts with media_id, file_path, role
        task_type: The task type that created this media
    """
    if not source_inputs:
        return

    # Delete any existing lineage for this media (handles retries/race conditions)
    await session.execute(
        delete(MediaLineage).where(MediaLineage.media_id == media_id)
    )

    # A source deleted since the job started keeps its file path, like an
    # external file, rather than pointing at a Media row that is gone.
    present = await existing_media_ids(session, [s.get('media_id') for s in source_inputs])
    for i, source in enumerate(source_inputs):
        source_id = coerce_media_ref(source.get('media_id'))
        if source_id not in present:
            source_id = None
        lineage = MediaLineage(
            media_id=media_id,
            source_media_id=source_id,
            source_file_path=source.get('file_path') if source_id is None else None,
            source_order=i,
            task_type=task_type,
            relationship_type=relationship_type,
        )
        session.add(lineage)

    log.info(f"Added {len(source_inputs)} lineage entries for media {media_id}")


async def propagate_tool_lineage(
    session: AsyncSession,
    media_id: int,
    source_media_ids: list[int] | None = None,
    own_tool_id: str | None = None,
) -> None:
    """
    Populate media_tool_lineage for a new media item.

    Collects tool IDs from:
    1. The item's own tool_id (if it was directly generated)
    2. All tool_ids inherited from source items' lineage chains

    Note: The caller is responsible for committing the session.

    Args:
        session: Database session to use
        media_id: The newly created media item ID
        source_media_ids: List of source media IDs (parents)
        own_tool_id: The tool that directly created this media item (if any)
    """
    tool_ids = set()

    if own_tool_id:
        tool_ids.add(own_tool_id)

    if source_media_ids:
        # Collect all tool_ids from source items' lineage
        result = await session.execute(
            select(MediaToolLineage.full_tool_id)
            .where(MediaToolLineage.media_id.in_(source_media_ids))
        )
        for row in result.scalars():
            tool_ids.add(row)

    if not tool_ids:
        return

    # Delete any existing tool lineage for this media (handles retries)
    await session.execute(
        delete(MediaToolLineage).where(MediaToolLineage.media_id == media_id)
    )

    for tid in tool_ids:
        session.add(MediaToolLineage(media_id=media_id, full_tool_id=tid))

    log.info(f"Added {len(tool_ids)} tool lineage entries for media {media_id}")
