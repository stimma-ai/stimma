"""Queue evidenced historical releases in an offline profile. Dry-run by default.

From the backend directory, run
    uv run python -m repair_released_media --profile PROFILE
with the normal sandbox environment. Repeat with --apply to commit the durable
queue. Stop the app for both passes so its separate Flow state databases are
stable. Restarting the app drains the queue through the normal deletion worker.
"""

import argparse
import asyncio
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from sqlalchemy import String, cast, select, text

from core.profile_context import ProfileScope
from database import (
    AssetRevision,
    Database,
    Flow,
    GenerationJob,
    MediaItem,
    MediaOwner,
    WorkingDocument,
)
from delete_operations import collectible_released_media, queue_released_media
from implicit_markers import IMAGE_EDITOR_TOOL_ID


def _flow_results(path: Path):
    """Require readable, typed equation results, including sibling equations."""

    def integers(value):
        if type(value) is int:
            yield value
        elif isinstance(value, (list, dict)):
            for item in value.values() if isinstance(value, dict) else value:
                yield from integers(item)

    results = {}
    referenced = set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for key, raw in db.execute(
            "SELECT equation_key, result_media_ids FROM equations"
        ):
            ids = json.loads(raw) if raw is not None else []
            if not isinstance(ids, list) or any(type(i) is not int for i in ids):
                raise ValueError("unexpected equation result IDs")
            results[key] = set(ids)
            referenced.update(ids)
        # Forks can have persisted selections without their own strong edges.
        # Treat ambiguous integers in restorable state conservatively.
        for row in db.execute("""
            SELECT result, definition FROM equations
            UNION ALL SELECT payload, resolution FROM tasks
            UNION ALL SELECT resolution, NULL FROM hitl_results
        """):
            for raw in row:
                if raw is not None:
                    referenced.update(integers(json.loads(raw)))
    return results, referenced


async def repair(session, flows_dir: Path, *, apply: bool):
    # Take the profile write reservation before discovering evidence so an
    # ownership change cannot slip between discovery and the durable queue.
    await session.execute(text("BEGIN IMMEDIATE" if apply else "BEGIN"))
    evidence = defaultdict(set)
    flow_results = {}
    protected = set()
    for path in flows_dir.glob("*/state.db"):
        results, referenced = _flow_results(path)
        flow_results[path.parent.name] = results
        protected.update(referenced)
    retired = await session.execute(
        select(MediaOwner.root_id, MediaOwner.media_id).where(
            MediaOwner.root_kind == "flow_equation",
            MediaOwner.role.in_(["result", "ephemeral"]),
            MediaOwner.deleted_at.is_not(None),
        )
    )
    trashed = set(
        await session.scalars(select(Flow.id).where(Flow.deleted_at.is_not(None)))
    )
    for root, media_id in retired:
        flow, sep, key = root.partition(":")
        if (
            not sep
            or not flow.isascii()
            or not flow.isdecimal()
            or int(flow) not in trashed
        ):
            continue
        if flow_results.get(flow, {}).get(key) and media_id not in protected:
            evidence["replaced_flow_result"].add(media_id)

    jobs = await session.execute(
        select(
            GenerationJob.output_context_id,
            GenerationJob.result_media_id,
            GenerationJob.result_media_ids,
        ).where(
            GenerationJob.status == "completed",
            GenerationJob.output_disposition == "context",
            GenerationJob.output_context_kind == "working_document",
            GenerationJob.result_asset_id.is_(None),
            ~select(WorkingDocument.id)
            .where(cast(WorkingDocument.id, String) == GenerationJob.output_context_id)
            .exists(),
        )
    )
    for root, first, raw in jobs:
        if (
            not root
            or not root.isascii()
            or not root.isdecimal()
            or str(int(root)) != root
            or int(root) < 1
        ):
            continue
        try:
            ids = json.loads(raw) if raw else []
        except ValueError:
            continue
        if not isinstance(ids, list) or any(type(i) is not int or i <= 0 for i in ids):
            continue
        if first is not None:
            ids.append(first)
        evidence["missing_editor_document"].update(ids)

    revisions = await session.execute(
        select(
            MediaOwner.media_id,
            MediaOwner.idempotency_key,
            AssetRevision.primary_media_id,
            AssetRevision.autosave,
            AssetRevision.deleted_at,
        )
        .join(AssetRevision, cast(AssetRevision.id, String) == MediaOwner.root_id)
        .join(MediaItem, MediaItem.id == MediaOwner.media_id)
        .where(
            MediaOwner.root_kind == "asset_revision",
            MediaOwner.role == "primary",
            MediaOwner.deleted_at.is_not(None),
            MediaItem.tool_id == IMAGE_EDITOR_TOOL_ID,
        )
    )
    for media_id, key, primary, autosave, deleted in revisions:
        if key == f"editor-output:{media_id}:revision" and (
            primary != media_id or (autosave and deleted is not None)
        ):
            evidence["former_editor_revision"].add(media_id)

    candidates = set().union(*evidence.values())
    eligible = {
        item.id
        for item in await collectible_released_media(session, candidates - protected)
    }
    if apply:
        await queue_released_media(session, eligible)
        await session.commit()
    else:
        await session.rollback()
    return {kind: sorted(ids & eligible) for kind, ids in evidence.items()}


async def main():
    import app_dirs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    profile = args.profile
    if Path(profile).name != profile or profile in {"", ".", ".."}:
        parser.error("expected a profile id")
    path = app_dirs.get_database_path(profile)
    if not path.is_file():
        parser.error("profile database does not exist")
    db = Database(str(path))
    try:
        with ProfileScope(profile):
            async with db.async_session_maker() as session:
                report = await repair(session, path.parent / "flows", apply=args.apply)
        print(json.dumps({"applied": args.apply, "eligible_media": report}, indent=2))
    finally:
        await db.async_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
