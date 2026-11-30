"""Per-profile monotonically incrementing deletion epoch.

Stored in the profile database's ``_meta`` key-value table as a single integer
counter. Bumped whenever media items or assets are permanently deleted so
clients can detect offline permanent deletions without the server ever storing
a tombstone log of deleted media IDs or hashes.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from database import DatabaseMeta

DELETION_EPOCH_META_KEY = "deletion_epoch"


async def get_deletion_epoch(session: AsyncSession) -> int:
    """Return the current deletion epoch for the profile DB (0 if never bumped)."""
    raw = await session.scalar(
        select(DatabaseMeta.value).where(DatabaseMeta.key == DELETION_EPOCH_META_KEY)
    )
    if raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


async def bump_deletion_epoch(session: AsyncSession) -> int:
    """Atomically increment and return the profile DB's deletion epoch.

    Caller owns committing the surrounding transaction.
    """
    result = await session.execute(
        text(
            "INSERT INTO _meta (key, value) VALUES (:key, '1') "
            "ON CONFLICT(key) DO UPDATE SET value = "
            "CAST(COALESCE(CAST(value AS INTEGER), 0) + 1 AS TEXT) "
            "RETURNING value"
        ),
        {"key": DELETION_EPOCH_META_KEY},
    )
    row = result.first()
    if row is None or row[0] is None:
        return await get_deletion_epoch(session)
    try:
        return max(1, int(row[0]))
    except (TypeError, ValueError):
        return 1


def _read_epoch_from_sqlite_file(db_path: Path) -> int:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
    try:
        row = conn.execute(
            "SELECT value FROM _meta WHERE key = ?",
            (DELETION_EPOCH_META_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row or row[0] is None:
        return 0
    try:
        return max(0, int(row[0]))
    except (TypeError, ValueError):
        return 0


async def get_profile_deletion_epoch(profile_id: str) -> int:
    """Read the deletion epoch for ``profile_id`` from the database registry."""
    from database_registry import get_database_registry

    registry = get_database_registry()
    if not profile_id or not registry.has_profile(profile_id):
        return 0
    try:
        db = registry.get_database(profile_id)
        raw_path = getattr(db, "db_path", None)
        if raw_path and str(raw_path) != ":memory:":
            path = Path(raw_path)
            if path.is_file():
                return await asyncio.to_thread(_read_epoch_from_sqlite_file, path)
        async with db.async_session_maker() as session:
            return await get_deletion_epoch(session)
    except Exception:
        return 0
