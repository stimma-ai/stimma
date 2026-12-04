"""Stimma Cloud chat models: a per-profile setting, and the upgrade that decides it.

Stimma Cloud sells generation. Its chat models stay in the product only for the
profiles that use them: the ``cloud_chat_models`` profile setting (shown on the
Stimma account page) puts them in the pickers and in automatic selection.

The setting arrives off for everyone. So that nothing that works today breaks,
the upgrade turns it on, once per install, for each profile where the Agent or
the Fast slot runs on a Cloud model right now, whether chosen by hand or by
automatic selection. Every other profile starts with it off.
"""
from __future__ import annotations

from typing import Optional

from core.logging import get_logger

log = get_logger(__name__)


def set_cloud_chat_models(profile_id: str, enabled: bool) -> None:
    """Turn Stimma Cloud chat models on or off for one profile."""
    from config import reload_settings
    from config_writer import patch_profile_section

    patch_profile_section(profile_id, "cloud_chat_models", bool(enabled))
    reload_settings()
    log.info("cloud chat models set", profile=profile_id, enabled=bool(enabled))


def _cloud_would_answer() -> bool:
    """Whether automatic selection could have chosen a Cloud model before this setting.

    Read from what is on disk, with no network: signed in, outside Privacy
    Lockdown, and an account that has held credits (a zero balance today is
    still someone using Cloud chat, just out of credits).
    """
    from auth_storage import load_auth_state
    from llm_resolver import account_ever_had_credits
    from privacy_lockdown import is_privacy_lockdown_enabled

    if is_privacy_lockdown_enabled():
        return False
    try:
        return account_ever_had_credits(load_auth_state())
    except Exception:  # noqa: BLE001 — unreadable auth state means not signed in
        return False


def _slot_uses_cloud(slot: str, slug: Optional[str], *, cloud: bool) -> bool:
    """Whether a slot's saved choice runs on a Cloud model today."""
    import llm_resolver
    from llm_resolver import PROJECT_SLOT_ROLES

    slug = llm_resolver.normalize_model_slug(slug) or "auto"
    if slug.startswith("stimma:"):
        return True
    roles = PROJECT_SLOT_ROLES[slot]
    if slug == "local":
        endpoint = llm_resolver._wire_role_config(roles[0])
        if endpoint and endpoint.endpoint and endpoint.endpoint.url:
            return False
    elif slug != "auto" and llm_resolver._get_provider_model_config(slug, role=roles[0]) is not None:
        return False
    # Automatic, or a saved model that no longer runs (which falls back to
    # automatic): Cloud only if automatic selection would pick it.
    if not cloud:
        return False
    candidates = llm_resolver.auto_candidates(cloud_available=True)
    return any(
        (llm_resolver.select_auto_model(candidates, role) or "").startswith("stimma:")
        for role in roles
    )


def profile_uses_cloud_chat(profile, *, cloud: bool) -> bool:
    models = profile.agent.models
    return any(
        _slot_uses_cloud(slot, getattr(models, slot).model, cloud=cloud)
        for slot in ("agent", "fast")
    )


def migrate_cloud_chat_models() -> list[str]:
    """Decide each profile's setting once per install. Returns the profiles turned on."""
    from config import get_settings, reload_settings
    from config_writer import patch_global_section, patch_profile_section

    settings = get_settings()
    if settings.cloud_chat_models_migrated:
        return []
    cloud = _cloud_would_answer()
    turned_on = []
    for profile in settings.profiles:
        if profile.cloud_chat_models:
            continue
        try:
            uses = profile_uses_cloud_chat(profile, cloud=cloud)
        except Exception:  # noqa: BLE001 — when unsure, keep what works today
            log.warning("could not tell whether a profile uses cloud chat", profile=profile.id,
                        exc_info=True)
            uses = True
        if uses:
            patch_profile_section(profile.id, "cloud_chat_models", True)
            turned_on.append(profile.id)
    patch_global_section("cloud_chat_models_migrated", True)
    reload_settings()
    log.info("cloud chat models decided", turned_on=turned_on,
             profiles=len(settings.profiles))
    return turned_on
