"""Plan models in Stimma's model pickers, and the model roles a new connection fills.

A connected Claude or Antigravity plan is saved as a provider of its own kind
("claude", "antigravity"), the way a ChatGPT plan is saved as kind "chatgpt",
so its models appear in every model picker grouped under the plan. Chats on
these two plans run through their own programs (``agent_runtime``), and so do
small calls (``agent_runtime.small_calls``); automatic selection takes the
plan's own defaults for each slot.

When any connection finishes, or a local model is first turned on, the
profile's model slots that are unset or name nothing that can run are filled:
Agent (chats and flows) and Fast (the tool screen, Fluent and quick tasks). A
slot the person chose and that still works is never changed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Optional

from core.logging import get_logger

from .base import Model

log = get_logger(__name__)

# Plans that chat through the vendor's own program.
PROGRAM_KINDS = ("claude", "antigravity")
PLAN_NAMES = {"claude": "Claude", "antigravity": "Antigravity", "chatgpt": "ChatGPT"}
VENDORS = {"claude": "anthropic", "antigravity": "google"}
# Program-run plans have no public API address; this marks the route, it is never called.
ROUTE_URLS = {"claude": "plan://claude", "antigravity": "plan://antigravity"}
CONTEXT_TOKENS = {"claude": 200_000, "antigravity": 1_000_000}

# The profile's two model slots, each checked through the role that leads it.
SLOT_ROLES = {"agent": "chat", "fast": "quick_task"}


def is_program_kind(kind: Optional[str]) -> bool:
    return kind in PROGRAM_KINDS


# ---------------------------------------------------------------------------
# Plan models in the pickers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def model_config(kind: str, provider_id: str, model: Model):
    from config import LLMProviderModelConfig, LLMReasoningConfig

    levels = list(model.efforts)
    if levels:
        default = "medium" if "medium" in levels else levels[len(levels) // 2]
        # Claude Code can turn thinking off, so a Claude model offers an "off" rung below its
        # efforts, and quick work (the Fast slot) starts there.
        off = kind == "claude" and "off" not in levels
        if off:
            levels = ["off", *levels]
        reasoning = LLMReasoningConfig(mode="optional" if off else "required", levels=levels,
                                       default=default, quick_task=levels[0], control="none")
    else:
        reasoning = LLMReasoningConfig()
    return LLMProviderModelConfig(
        id=f"{provider_id}:{model.id}",
        model_id=model.id,
        name=model.name or model.id,
        model_vendor=VENDORS.get(kind),
        max_context_tokens=CONTEXT_TOKENS.get(kind, 200_000),
        input_modalities=["text", "image"],
        supports_tools=True,
        reasoning=reasoning,
    )


def sync_models(kind: str, models: list[Model], *, live: Optional[bool] = None):
    """Save a program plan's model list as its provider entry. Returns the entry, or None.

    ``live`` (default: the list's own ``live`` flag) says the plan just gave
    this list; only a live list moves model roles to newer versions. The
    plan's own list (live, or cached: ``current``) replaces the saved models,
    and an empty one leaves the plan connected with no models to pick. A
    saved or built-in list is shown only while the plan has nothing saved; it
    never replaces the models the roles name.
    """
    import routes.models as models_route
    from config import LLMProviderConfig

    if not is_program_kind(kind):
        return None
    if live is None:
        live = bool(getattr(models, "live", True))
    current = live or bool(getattr(models, "current", False))
    providers = list(models_route.get_settings().llm_providers)
    provider = next((p for p in providers if p.kind == kind and not p.deleted_at), None) \
        or next((p for p in providers if p.kind == kind), None)
    if not models and (not current or provider is None or provider.deleted_at):
        return None
    if provider is not None and not current and not provider.deleted_at and provider.models:
        return provider
    if provider is None:
        provider = LLMProviderConfig(id=f"{kind}-plan", kind=kind, name=PLAN_NAMES[kind],
                                     base_url=ROUTE_URLS[kind])
        providers.append(provider)
    previous = {m.model_id: m for m in provider.models}
    by_name = {m.name: m for m in provider.models}
    refreshed = []
    for model in models:
        config = model_config(kind, provider.id, model)
        prior = previous.get(config.model_id) or by_name.get(config.name)
        if prior is not None:
            config.enabled = prior.enabled
            config.content_policy_enabled = prior.content_policy_enabled
            config.extra_system_prompt = prior.extra_system_prompt
        refreshed.append(config)
    if not (not provider.deleted_at and provider.enabled
            and [m.model_dump() for m in refreshed] == [m.model_dump() for m in provider.models]):
        provider.models = refreshed
        provider.name = PLAN_NAMES[kind]
        provider.base_url = ROUTE_URLS[kind]
        provider.enabled = True
        provider.deleted_at = None
        provider.last_tested_at = _now_iso()
        provider.last_test_passed = True
        provider.last_error = None
        provider.credentials_validated_at = provider.last_tested_at
        models_route._save_providers(providers)
    if live:
        follow_newer(kind, provider.id, refreshed)
    return provider


def newer_models(kind: str, provider_id: str, saved_ids: Iterable[str], models: Iterable) -> dict[str, str]:
    """{old slug: new slug} for chosen models a newer version of the same series replaces.

    A model the plan still lists stays. Otherwise its choice moves to the
    newest model of its series only when that one's version is higher: never
    to an older version, and never from a versioned model to a bare alias.
    """
    from .model_series import series_of

    listed: set[str] = set()
    newest: dict[str, tuple[str, tuple]] = {}
    for model in models:
        model_id = getattr(model, "model_id", None) or model.id
        listed.add(model_id)
        found = series_of(kind, model_id)
        if found and (found.series not in newest or found.version > newest[found.series][1]):
            newest[found.series] = (model_id, found.version)
    prefix = f"{provider_id}:"
    out = {}
    for slug in saved_ids:
        if not slug.startswith(prefix) or slug[len(prefix):] in listed:
            continue
        found = series_of(kind, slug[len(prefix):])
        target = newest.get(found.series) if found else None
        if target is not None and target[1] > found.version:
            out[slug] = f"{prefix}{target[0]}"
    return out


def follow_newer(kind: str, provider_id: str, models: Iterable) -> None:
    """Point every profile's roles that chose a replaced model of this plan at its newer one."""
    try:
        import routes.models as models_route

        models = list(models)
        updates = {}
        moved = 0
        for profile in getattr(models_route.get_settings(), "profiles", None) or []:
            agent = profile.agent.model_dump()
            roles = dict(agent.get("models") or {})
            chosen = [s["model"] for s in roles.values() if isinstance(s, dict) and isinstance(s.get("model"), str)]
            replaced = newer_models(kind, provider_id, chosen, models)
            if not replaced:
                continue
            for role, selection in roles.items():
                if isinstance(selection, dict) and selection.get("model") in replaced:
                    roles[role] = {**selection, "model": replaced[selection["model"]]}
                    moved += 1
            agent["models"] = roles
            updates[profile.id] = agent
        if updates:
            save_profile_agents(updates)
            log.info("model roles moved to newer models", count=moved)
    except Exception:
        log.warning("could not move model roles to newer models", exc_info=True)


async def series_list_changed() -> None:
    """A new model series list arrived: show each connected plan's models under it."""
    import chatgpt_auth

    from . import get_provider, programs

    for kind in PROGRAM_KINDS:
        if programs.is_enabled(kind):
            try:
                await get_provider(kind).refresh_picker()
            except Exception:
                log.warning("could not refresh plan models", kind=kind, exc_info=True)
    account = chatgpt_auth.load_account()
    if account is not None and account.models and chatgpt_auth.is_signed_in():
        from .chatgpt import sync_model_settings

        try:
            # The saved list, not one the plan just gave: roles stay where they are.
            await sync_model_settings(account.models, follow=False)
        except ValueError:
            pass


def save_profile_agents(updates: dict[str, dict]) -> None:
    from config import reload_settings
    from config_writer import patch_profile_section

    for profile_id, agent in updates.items():
        patch_profile_section(profile_id, "agent", agent)
    reload_settings()


def remove_models(kind: str) -> None:
    """Take a plan's models out of the pickers after sign-out."""
    import routes.models as models_route

    providers = list(models_route.get_settings().llm_providers)
    changed = False
    for provider in providers:
        if provider.kind == kind and not provider.deleted_at:
            provider.deleted_at = _now_iso()
            changed = True
    if changed:
        models_route._save_providers(providers)


def saved_models(kind: str, provider) -> list[Model]:
    """A provider's saved models as plan models, with the plan's defaults marked."""
    from .model_series import mark_defaults, series_of

    models = []
    for config in provider.models:
        found = series_of(kind, config.model_id)
        models.append(Model(id=config.model_id, name=config.name, series=found.series if found else ""))
    mark_defaults(kind, models)
    return models


def default_slugs(provider_id: str, models: Iterable[Model]) -> tuple[Optional[str], Optional[str]]:
    """The (agent, fast) model slugs a plan's defaults name, falling back to its first model."""
    models = list(models)
    agent = next((m for m in models if "agent" in m.default_for), None) or (models[0] if models else None)
    fast = next((m for m in models if "fast" in m.default_for), None) or agent
    slug = lambda m: f"{provider_id}:{m.id}" if m else None  # noqa: E731
    return slug(agent), slug(fast)


async def plan_connected(kind: str, models: list[Model], *, missing: Optional[list[str]] = None) -> None:
    """A plan finished connecting: show its models and fill the roles nothing runs.

    ``missing`` is ``roles_without_model()`` from before the plan's models were
    saved, for a plan whose models automatic selection may already choose.
    Without it, it is taken here before they are saved: automatic selection
    chooses Claude and Antigravity models too, so afterwards a slot that
    found nothing before would look set.
    """
    try:
        if missing is None:
            missing = await roles_without_model()
        if is_program_kind(kind):
            provider = sync_models(kind, models)
            provider_id = provider.id if provider else None
            if provider is not None and any(m.id not in {c.model_id for c in provider.models} for m in models):
                # A saved or built-in list didn't replace the saved models; defaults come from those.
                models = saved_models(kind, provider)
        else:
            import routes.models as models_route

            provider_id = next((p.id for p in models_route.get_settings().llm_providers
                                if p.kind == kind and not p.deleted_at), None)
        if provider_id and models:
            agent, fast = default_slugs(provider_id, models)
            await fill_roles(agent=agent, fast=fast, missing=missing)
    except Exception:
        log.warning("could not add plan models", kind=kind, exc_info=True)


# ---------------------------------------------------------------------------
# Model roles
# ---------------------------------------------------------------------------


async def _slug_runs(role: str, slug: str) -> bool:
    import llm_resolver

    if slug == "local":
        config = llm_resolver._wire_role_config(role)
        return bool(config and config.endpoint and config.endpoint.url)
    if llm_resolver._get_provider_model_config(slug, role=role) is not None:
        return True
    if slug.startswith("stimma:"):
        return llm_resolver.cloud_model_runs_now(slug)
    return False


async def roles_without_model() -> list[str]:
    """Profile slots ("agent", "fast") left on Automatic that find nothing to run.

    These are the only slots connecting something fills. A slot the person
    set keeps its choice, whether or not that model can run right now: a
    choice that can't run yields to another model only for that run.
    """
    import llm_resolver

    settings = llm_resolver.get_settings()
    missing = []
    for slot, role in SLOT_ROLES.items():
        slug = llm_resolver.normalize_model_slug(settings.get_role_model_slug(role)) or "auto"
        if slug != "auto":
            continue
        resolved = await llm_resolver.resolve_auto_slug(role)
        runs = bool(resolved and resolved != "auto" and await _slug_runs(role, resolved))
        if not (runs or await _slug_runs(role, "local")):
            missing.append(slot)
    return missing


def set_roles(assignments: dict[str, str]) -> None:
    """Save model choices for some of the current profile's slots (automatic effort)."""
    from config import get_settings, reload_settings
    from config_writer import patch_profile_section
    from core.profile_context import get_current_profile

    if not assignments:
        return
    profile_id = get_current_profile()
    agent_data = get_settings().get_agent_for_profile(profile_id).model_dump()
    models = dict(agent_data.get("models") or {})
    for role, slug in assignments.items():
        models[role] = {"model": slug, "effort": None}
    agent_data["models"] = models
    patch_profile_section(profile_id, "agent", agent_data)
    reload_settings()
    log.info("model slots filled", profile=profile_id, slots=sorted(assignments))


async def fill_roles(*, agent: Optional[str], fast: Optional[str],
                     missing: Optional[list[str]] = None) -> dict[str, str]:
    """Point the slots that have no working model at ``agent`` / ``fast``.

    ``missing`` is the list from ``roles_without_model`` taken before the new
    model was saved; without it the roles are checked now.
    """
    if missing is None:
        missing = await roles_without_model()
    assignments = {}
    for slot in missing:
        slug = agent if slot == "agent" else (fast or agent)
        if slug:
            assignments[slot] = slug
    set_roles(assignments)
    return assignments
