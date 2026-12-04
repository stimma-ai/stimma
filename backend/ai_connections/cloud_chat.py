"""Stimma Cloud chat models: a per-profile setting, and the upgrade that decides it.

Stimma Cloud sells generation. Its chat models stay in the product only for the
profiles that use them: the ``cloud_chat_models`` profile setting (shown on the
Stimma account page) puts them in the pickers and in automatic selection.

A profile with no saved value has not been decided yet and keeps Cloud chat
models on. At startup each undecided profile is decided once, and the answer is
saved on that profile: on wherever the profile ran, or could have run, a Cloud
chat model before this setting existed; off only where that is certain not to
be so. A profile the person turned off stays off; a profile restored from an
older install arrives undecided and is decided the same way.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from core.logging import get_logger

log = get_logger(__name__)

# Roles as they were before the two slots, each with its own saved choice.
_ROLES = ("chat", "flow", "quick_task", "tool_assistant")
# A quoted Cloud model id in a flow program, from when flows could name a model.
_QUOTED_CLOUD_SLUG = re.compile(r"""["']stimma:[\w.\-]+["']""")
_CATALOG_TIMEOUT_SECONDS = 8.0


def set_cloud_chat_models(profile_id: str, enabled: bool) -> None:
    """Turn Stimma Cloud chat models on or off for one profile."""
    from config import reload_settings
    from config_writer import patch_profile_section

    patch_profile_section(profile_id, "cloud_chat_models", bool(enabled))
    reload_settings()
    log.info("cloud chat models set", profile=profile_id, enabled=bool(enabled))


def _cloud_could_answer() -> bool:
    """Whether automatic selection could have reached a Cloud model before this setting.

    Signed in with an account that has held credits (a zero balance today is
    still someone using Cloud chat, just out of credits). Privacy Lockdown is a
    switch the person can turn off again, so it does not count here.
    """
    from auth_storage import load_auth_state
    from llm_resolver import account_ever_had_credits

    try:
        return account_ever_had_credits(load_auth_state())
    except Exception:  # noqa: BLE001 — unreadable auth state means not signed in
        return False


async def _load_cloud_catalog() -> bool:
    """Fetch the Cloud model list, once. False when it can't be had quickly."""
    import llm_resolver
    from privacy_lockdown import is_privacy_lockdown_enabled

    if is_privacy_lockdown_enabled():
        return False
    try:
        await asyncio.wait_for(llm_resolver.ensure_catalog_cache(), _CATALOG_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 — offline or slow: undecidable, not fatal
        log.info("cloud model list unavailable while deciding cloud chat models", exc_info=True)
    return bool(llm_resolver._catalog_cache)


@dataclass
class _Usage:
    """What a profile has saved that bears on Cloud chat."""

    cloud_pin: bool = False
    # Roles that ran on automatic selection: nothing saved, or a saved model
    # that could not run and fell back to automatic.
    automatic: set[str] = field(default_factory=set)

    def see(self, slug: Optional[str], role: str) -> None:
        import llm_resolver

        slug = llm_resolver.normalize_model_slug(slug)
        if not slug or slug == "auto":
            self.automatic.add(role)
        elif slug.startswith("stimma:") or ":" not in slug and slug != "local":
            # Cloud ids, and the older bare Cloud aliases.
            self.cloud_pin = True
        elif slug != "local" and llm_resolver._get_provider_model_config(slug, role=role) is None:
            self.automatic.add(role)


def _raw_profiles() -> Optional[dict[str, dict]]:
    """Profiles as saved, before any reading folds or fills them in.

    None for an older config with no profiles list, whose one profile exists
    only in memory until something saves it.
    """
    import app_dirs
    import yaml

    data = yaml.safe_load(app_dirs.get_config_path().read_text()) or {}
    if "profiles" not in data:
        return None
    return {p.get("id"): p for p in data.get("profiles") or [] if isinstance(p, dict)}


def _saved_form(profile, cloud_chat_models: bool) -> dict:
    """A profile that exists only in memory, as it would be saved."""
    return {
        "id": profile.id,
        "name": profile.name,
        "folders": [folder.model_dump() for folder in profile.folders],
        "legacy_managed_roots": list(profile.legacy_managed_roots),
        "markers": [marker.model_dump(exclude_none=True) for marker in profile.markers],
        "cloud_chat_models": cloud_chat_models,
    }


def _save_decision(profile, uses: bool, in_memory: bool) -> bool:
    """Save the decision unless one was saved meanwhile. Returns whether it was."""
    from config_writer import save_profiles_if_none, set_profile_section_if_unset

    if in_memory:
        return save_profiles_if_none([_saved_form(profile, uses)])
    return set_profile_section_if_unset(profile.id, "cloud_chat_models", uses)


async def _announce_decisions() -> None:
    """Pickers and Settings re-read the model list once the decision is saved."""
    from utils.websocket import ws_manager

    try:
        await ws_manager.broadcast("llm_providers_updated", {}, include_profile=False)
    except Exception:  # noqa: BLE001 — open windows catch up on their next read
        log.info("could not announce the cloud chat models decision", exc_info=True)


def _selection_model(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        return value.get("model")
    return value if isinstance(value, str) else None


def _profile_choices(raw_profile: dict, usage: _Usage) -> None:
    """The profile's own model choices, under the role names they had, plus the slots."""
    from config import slot_for_role

    models = ((raw_profile.get("agent") or {}).get("models")) or {}
    for role in _ROLES:
        own = _selection_model(models.get(role))
        slot = _selection_model(models.get(slot_for_role(role)))
        usage.see(own if own and own != "auto" else slot, role)
    # Any other saved choice counts as a pin when it names Cloud.
    for value in models.values():
        model = _selection_model(value)
        if model and model.startswith("stimma:"):
            usage.cloud_pin = True


def _open_profile_session(profile_id: str):
    from database_registry import get_database_registry

    return get_database_registry().get_database(profile_id).async_session_maker()


async def _database_choices(profile_id: str, usage: _Usage) -> None:
    """Choices saved in the profile's library: projects, chats and frozen flows."""
    from database import Chat, Project, UserTool
    from llm_resolver import PROJECT_ROLE_COLUMNS
    from sqlalchemy import select

    async with _open_profile_session(profile_id) as session:
        columns = [getattr(Project, PROJECT_ROLE_COLUMNS[role]) for role in _ROLES]
        for row in (await session.execute(
                select(*columns).where(Project.deleted_at.is_(None)))).all():
            for role, slug in zip(_ROLES, row):
                if slug:
                    usage.see(slug, role)
        for (slug,) in (await session.execute(
                select(Chat.model_slug).distinct().where(
                    Chat.deleted_at.is_(None), Chat.model_slug.is_not(None)))).all():
            usage.see(slug, "chat")
        tools = (await session.execute(
            select(UserTool.model_slug, UserTool.program_text))).all()
        for slug, program in tools:
            if slug:
                usage.see(slug, "flow")
            if program and _QUOTED_CLOUD_SLUG.search(program):
                usage.cloud_pin = True


def _flow_program_choices(profile_id: str, usage: _Usage) -> None:
    """Flow programs that name a Cloud model (written when flows could call one)."""
    from flow_runtime.paths import get_flows_root

    root = get_flows_root(profile_id)
    if not root.is_dir():
        return
    for program in root.glob("*/program.py"):
        try:
            if _QUOTED_CLOUD_SLUG.search(program.read_text(errors="ignore")):
                usage.cloud_pin = True
                return
        except OSError:
            continue


async def profile_usage(profile_id: str, raw_profile: dict) -> _Usage:
    usage = _Usage()
    _profile_choices(raw_profile, usage)
    if not usage.cloud_pin:
        await _database_choices(profile_id, usage)
    if not usage.cloud_pin:
        _flow_program_choices(profile_id, usage)
    return usage


def automatic_ran_on_cloud(roles: set[str]) -> bool:
    """With the Cloud catalog loaded: whether automatic chose Cloud for any of ``roles``.

    Checked under the per-role rules from before the slots and under today's,
    so either one choosing Cloud counts.
    """
    import llm_resolver
    from model_tiers import PRE_SLOT_ROLE_TIERS, ROLE_TIERS, select_auto_model

    candidates = llm_resolver.auto_candidates(cloud_available=True)
    return any(
        (select_auto_model(candidates, role, tiers) or "").startswith("stimma:")
        for role in roles
        for tiers in (PRE_SLOT_ROLE_TIERS, ROLE_TIERS)
    )


async def migrate_cloud_chat_models() -> list[str]:
    """Decide each undecided profile's setting. Returns the profiles turned on.

    The decision is saved only where the profile is still undecided when it is
    written: a choice the person made while this ran is kept.
    """
    from config import get_settings, reload_settings

    settings = get_settings()
    raw = _raw_profiles()
    in_memory = raw is None
    raw = raw or {}
    undecided = [p for p in settings.profiles
                 if (raw.get(p.id) or {}).get("cloud_chat_models") is None]
    if not undecided:
        return []

    cloud = _cloud_could_answer()
    catalog: Optional[bool] = None
    turned_on = []
    saved = 0
    for profile in undecided:
        profile_id = profile.id
        try:
            usage = await profile_usage(profile_id, raw.get(profile_id) or {})
            if usage.cloud_pin:
                uses = True
            elif not usage.automatic or not cloud:
                uses = False
            else:
                if catalog is None:
                    catalog = await _load_cloud_catalog()
                # Without the Cloud model list there is no telling what
                # automatic chose, so keep what may be working.
                uses = (not catalog) or automatic_ran_on_cloud(usage.automatic)
        except Exception:  # noqa: BLE001 — when unsure, keep what works today
            log.warning("could not tell whether a profile uses cloud chat", profile=profile_id,
                        exc_info=True)
            uses = True
        try:
            if not _save_decision(profile, uses, in_memory):
                continue
        except Exception:  # noqa: BLE001 — undecided stays on; try again next start
            log.warning("could not save the cloud chat models decision", profile=profile_id,
                        exc_info=True)
            continue
        saved += 1
        if uses:
            turned_on.append(profile_id)
    if saved:
        reload_settings()
        await _announce_decisions()
    log.info("cloud chat models decided", turned_on=turned_on, decided=saved)
    return turned_on
