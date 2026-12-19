"""The per-profile switch for videos built from clips with a program (off by default)."""

from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession

SWITCH_KEY = "experimental_productions"

# The last value read for each profile, for the few synchronous places (the SDK
# quick reference) that cannot query the database. The turn's context block
# reads the switch first, so this is current whenever the agent runs code.
_last_known: dict[str, bool] = {}


def _profile() -> str:
    from core.profile_context import get_current_profile

    try:
        return get_current_profile()
    except Exception:
        return "default"


async def productions_enabled(session: AsyncSession) -> bool:
    from database import UserPreference

    with session.no_autoflush:
        row = await session.get(UserPreference, SWITCH_KEY)
    enabled = False
    if row is not None:
        try:
            value = json.loads(row.value)
            enabled = isinstance(value, dict) and value.get("enabled") is True
        except (TypeError, ValueError):
            enabled = False
    _last_known[_profile()] = enabled
    return enabled


def productions_enabled_cached() -> bool:
    """The switch as last read for the current profile; off when never read."""
    return _last_known.get(_profile(), False)
