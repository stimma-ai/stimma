"""Plan models in Stimma's model pickers, and the model roles a new connection fills.

A connected Claude or Antigravity plan is saved as a provider of its own kind
("claude", "antigravity"), the way a ChatGPT plan is saved as kind "chatgpt",
so its models appear in every model picker grouped under the plan. Chatting
through these two plans runs through their own programs, which this version
does not do yet: picking one fails with a plain sentence (see
``llm_resolver``) and automatic selection never chooses one.

When any connection finishes, or a local model is first turned on, the
profile's model roles that are unset or name nothing that can run are filled:
the agent model for chat and flows, the fast model for quick tasks and the
tool assistant. A role the person chose and that still works is never changed.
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

AGENT_ROLES = ("chat", "flow")
FAST_ROLES = ("quick_task", "tool_assistant")


def is_program_kind(kind: Optional[str]) -> bool:
    return kind in PROGRAM_KINDS


def not_ready_message(kind: str) -> str:
    name = PLAN_NAMES.get(kind, kind)
    return f"Chatting through your {name} plan isn't available in this version yet; choose another model."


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
        reasoning = LLMReasoningConfig(mode="required", levels=levels, default=default,
                                       quick_task=levels[0], control="none")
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


def sync_models(kind: str, models: list[Model]):
    """Save a program plan's live model list as its provider entry. Returns the entry, or None."""
    import routes.models as models_route
    from config import LLMProviderConfig

    if not is_program_kind(kind) or not models:
        return None
    providers = list(models_route.get_settings().llm_providers)
    provider = next((p for p in providers if p.kind == kind and not p.deleted_at), None) \
        or next((p for p in providers if p.kind == kind), None)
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
    if (not provider.deleted_at and provider.enabled
            and [m.model_dump() for m in refreshed] == [m.model_dump() for m in provider.models]):
        return provider
    replaced = newer_models(kind, provider.models, refreshed)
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
    follow_newer(replaced)
    return provider


def newer_models(kind: str, old: Iterable, new: Iterable) -> dict[str, str]:
    """{old slug: new slug} for saved models a newer model of the same series replaces."""
    from .model_series import series_of

    new = list(new)
    kept = {m.model_id for m in new}
    by_series: dict[str, object] = {}
    for model in new:
        found = series_of(kind, model.model_id)
        series = found.series if found else None
        if series:
            by_series.setdefault(series, model)
    out = {}
    for model in old:
        if model.model_id in kept:
            continue
        found = series_of(kind, model.model_id)
        target = by_series.get(found.series if found else "")
        if target is not None:
            out[model.id] = target.id  # type: ignore[attr-defined]
    return out


def follow_newer(replaced: dict[str, str]) -> None:
    """Point every profile's roles that chose a replaced model at its newer one."""
    if not replaced:
        return
    try:
        import routes.models as models_route

        updates = {}
        for profile in getattr(models_route.get_settings(), "profiles", None) or []:
            agent = profile.agent.model_dump()
            models = dict(agent.get("models") or {})
            hit = False
            for role, selection in models.items():
                if isinstance(selection, dict) and selection.get("model") in replaced:
                    models[role] = {**selection, "model": replaced[selection["model"]]}
                    hit = True
            if hit:
                agent["models"] = models
                updates[profile.id] = agent
        if updates:
            save_profile_agents(updates)
            log.info("model roles moved to newer models", count=len(replaced))
    except Exception:
        log.warning("could not move model roles to newer models", exc_info=True)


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
    """
    try:
        if is_program_kind(kind):
            provider = sync_models(kind, models)
            provider_id = provider.id if provider else None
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
        if not await llm_resolver._cloud_is_available():
            return False
        if not llm_resolver._catalog_cache:
            return True
        candidates = llm_resolver.auto_candidates(cloud_available=True)
        return any(c.slug == slug for c in candidates)
    return False


async def roles_without_model() -> list[str]:
    """Profile roles that name nothing that can run now (automatic with nothing to pick counts)."""
    import llm_resolver

    settings = llm_resolver.get_settings()
    missing = []
    for role in AGENT_ROLES + FAST_ROLES:
        slug = llm_resolver.normalize_model_slug(settings.get_role_model_slug(role)) or "auto"
        if slug == "auto":
            # Automatic counts as set only while it finds something that runs.
            resolved = await llm_resolver.resolve_auto_slug(role)
            runs = bool(resolved and resolved != "auto" and await _slug_runs(role, resolved))
            runs = runs or await _slug_runs(role, "local")
        else:
            runs = await _slug_runs(role, slug)
        if not runs:
            missing.append(role)
    return missing


def set_roles(assignments: dict[str, str]) -> None:
    """Save model choices for some of the current profile's roles (automatic effort)."""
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
    log.info("model roles filled", profile=profile_id, roles=sorted(assignments))


async def fill_roles(*, agent: Optional[str], fast: Optional[str],
                     missing: Optional[list[str]] = None) -> dict[str, str]:
    """Point the roles that have no working model at ``agent`` / ``fast``.

    ``missing`` is the list from ``roles_without_model`` taken before the new
    model was saved; without it the roles are checked now.
    """
    if missing is None:
        missing = await roles_without_model()
    assignments = {}
    for role in missing:
        slug = agent if role in AGENT_ROLES else (fast or agent)
        if slug:
            assignments[role] = slug
    set_roles(assignments)
    return assignments
