"""
LLM configuration resolver.

Resolves the effective LLM configuration for a role, handling
the two source types: stimma_cloud and endpoint.

Two vocabularies meet here and are easy to confuse:

- **Settings roles** — ``quick_task``, ``tool_assistant``, ``chat``, ``flow``.
  Call sites ask for these. Each runs on one of the profile's two model slots
  (``config.ROLE_SLOTS``): Agent for chats and flows, Fast for the rest. The
  slots are what a profile stores and a project overrides.
- **Wire roles** — ``agent`` and ``agent-fast``. These are Stimma Cloud alias
  names and the keys of the legacy ``settings.llms`` endpoint pair. They are a
  routing detail; nothing user-facing should name them.

Every settings role maps onto one wire role (``WIRE_ROLE``), which decides only
the cloud alias and which reasoning level the model's catalog entry supplies.
"""
from contextlib import contextmanager
import contextvars
import os
from typing import Optional

from config import LEGACY_LLM_MODEL_SLUGS, get_settings, LLMEndpointConfig, slot_for_role
from core.logging import get_logger
from llm_provider_catalog import STIMMA_ROUTE, canonical_model_id, shadowed_routes
from model_tiers import ModelCandidate, ROLE_TIERS, seed_effort, select_auto_model
from privacy_lockdown import PrivacyLockdownError

log = get_logger(__name__)

# Settings role -> wire role. `quick_task` and `tool_assistant` run on the
# model's quick-task reasoning level (usually "off"); `chat` and `flow` run on
# its default level.
WIRE_ROLE: dict[str, str] = {
    "quick_task": "agent-fast",
    "tool_assistant": "agent-fast",
    "chat": "agent",
    "flow": "agent",
}

SETTINGS_ROLES = tuple(ROLE_TIERS)


def _wire_role(role: str) -> str:
    """Wire role for a settings role, tolerating a wire role passed straight in."""
    if role in ("agent", "agent-fast"):
        return role
    return WIRE_ROLE.get(role, "agent")


def _is_quick(role: str) -> bool:
    return _wire_role(role) == "agent-fast"


def cloud_chat_enabled(profile_id: Optional[str] = None) -> bool:
    """Whether this profile still uses Stimma Cloud chat models.

    Stimma Cloud sells generation; its chat models stay reachable only for the
    profiles that turned them on (or were using them when this setting arrived).
    Off, they are absent from the pickers and from automatic selection. A
    profile not decided yet keeps them, so nothing it runs stops working.
    """
    settings = get_settings()
    if profile_id is None:
        from core.profile_context import get_current_profile
        profile_id = get_current_profile()
    get_profile = getattr(settings, "get_profile", None)
    profile = get_profile(profile_id) if get_profile else None
    if profile is None:
        return False
    return getattr(profile, "cloud_chat_models", False) is not False


def _is_cloud_slug(slug: Optional[str]) -> bool:
    return bool(slug) and str(slug).startswith("stimma:")


def _is_cloud_choice(slug: str) -> bool:
    """A Stimma Cloud chat model: a ``stimma:`` id, or an older bare alias."""
    return slug not in ("auto", "local") and (_is_cloud_slug(slug) or ":" not in slug)


def cloud_model_runs_now(slug: str) -> bool:
    """Whether a Stimma Cloud chat model can be offered and run right now.

    Off for this profile, Privacy Lockdown, signed out, or an id missing from
    the Cloud model list once that list is known: it can't. An account out of
    credits can; topping up fixes that, not another model.
    """
    from privacy_lockdown import is_privacy_lockdown_enabled

    if not cloud_chat_enabled() or is_privacy_lockdown_enabled():
        return False
    try:
        from auth_storage import load_auth_state

        if not load_auth_state():
            return False
    except Exception:  # noqa: BLE001 — unreadable auth state means signed out
        return False
    # Older bare aliases go to Cloud as they are; only ids are listed.
    return not (_catalog_cache and _is_cloud_slug(slug)) or slug in _catalog_cache


def pinned_slug_falls_through(slug: Optional[str]) -> bool:
    """Whether a saved model choice can't run right now and yields to the next one down.

    The one rule for every saved choice (a chat's, a project's, a slot's): a
    Stimma Cloud chat model that can't run now (see ``cloud_model_runs_now``),
    a hosted model under Privacy Lockdown, and a model whose connection was
    removed, turned off or failed its check, or that was turned off itself. A
    model its server merely stopped serving does not yield: the person is
    asked to switch, and the switch moves saved choices with it.
    """
    slug = normalize_model_slug(slug)
    if not slug or slug in ("auto", "local"):
        return False
    if _is_cloud_choice(slug):
        return not cloud_model_runs_now(slug)
    provider = _provider_for_model_slug(slug)
    if provider is None:
        # No connection lists it: the connection was removed, or a refresh of
        # its live list retired the model (a plan keeps only its newest). Nothing
        # can run it, whatever its connection's state.
        return True
    if _provider_cannot_run(provider):
        return True
    if _get_provider_model_config(slug) is not None:
        return False
    model = next((m for m in provider.models if m.id == slug), None)
    return not (model is not None and not model.served)


def _provider_cannot_run(provider) -> bool:
    from privacy_lockdown import is_privacy_lockdown_enabled

    if is_privacy_lockdown_enabled() and provider.kind != "local":
        return True
    return bool(provider.deleted_at or not provider.enabled or provider.last_test_passed is False)


def _cloud_chat_off_error() -> "LLMNotConfiguredError":
    return LLMNotConfiguredError(
        "Stimma Cloud chat models are off. Choose another model, or turn them on "
        "in Settings > Stimma account.",
        code="llm_cloud_chat_off",
    )

# Type alias for configs that can be passed to llm_http
LLMEffectiveConfig = LLMEndpointConfig


def normalize_model_slug(model_slug: Optional[str]) -> Optional[str]:
    """Return the current catalog slug for a retired saved alias."""
    normalized = LEGACY_LLM_MODEL_SLUGS.get(model_slug, model_slug)
    if not normalized or ":" not in normalized:
        return normalized
    provider_id, model_id = normalized.split(":", 1)
    provider = next((p for p in getattr(get_settings(), "llm_providers", [])
                     if p.id == provider_id and p.kind in {"openai", "anthropic", "chatgpt"}), None)
    # A pin the provider still lists stays put (a plan may not list the newer model yet).
    if provider is not None and not any(m.model_id == model_id for m in provider.models):
        replacement = LEGACY_LLM_MODEL_SLUGS.get(f"stimma:{model_id}")
        if replacement:
            return f"{provider_id}:{replacement.split(':', 1)[1]}"
    return normalized


def acceptance_llm_enabled() -> bool:
    """Whether every role resolves to the acceptance lane's in-process LLM.

    ``STIMMA_TEST_LLM=configured`` keeps the fake generation tools but uses the
    configured models (the driver scenarios aim them at a scripted model server).
    """
    return bool(os.environ.get("STIMMA_TEST_PROVIDER")) and os.environ.get("STIMMA_TEST_LLM") != "configured"


def _acceptance_llm_config(role: str) -> Optional[LLMEndpointConfig]:
    """Deterministic in-process LLM used by the acceptance lane."""
    if not acceptance_llm_enabled():
        return None
    return LLMEndpointConfig(
        url="stimma://acceptance-llm",
        model=f"acceptance-{role}",
        api_key="dummy",
        max_context_tokens=32_000,
        content_policy_enabled=False,
        reasoning_method="none",
    )


class LLMUnavailableError(Exception):
    """Raised when an LLM surface cannot resolve to a usable backend."""

    code = "llm_unavailable"
    status_code = 400

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.code = code or self.code
        self.status_code = status_code or self.status_code


class LLMNotConfiguredError(LLMUnavailableError):
    """Raised when no LLM backend is available (no cloud auth, no local endpoint)."""

    code = "llm_not_configured"


class LLMInsufficientBalanceError(LLMUnavailableError):
    """Raised when the user is signed in but has no spendable balance."""

    code = "llm_insufficient_balance"


class LLMPrivacyLockdownError(LLMUnavailableError, PrivacyLockdownError):
    """Raised when a hosted model is called while Privacy Lockdown is on."""

    code = "llm_privacy_lockdown"


def refuse_under_lockdown(config) -> None:
    """Under Privacy Lockdown only local models run: refuse any other before a request goes out.

    Every model call passes here, whatever chose its model (a saved Fast or
    flow choice, a project override, a tool's pinned model), so a
    hosted connection, a subscription plan or Stimma Cloud never runs in
    lockdown. A connection counts as local only when it is the local kind; a
    config with no connection behind it (an older endpoint setting) counts as
    local only when its host is (``privacy_lockdown.is_local_endpoint_url``).
    """
    import privacy_lockdown

    if not privacy_lockdown.is_privacy_lockdown_enabled():
        return
    kind = getattr(config, "provider_kind", None)
    if kind == "local":
        return
    url = getattr(config, "url", None) or (config.get_api_base() if hasattr(config, "get_api_base") else None)
    if kind is None and privacy_lockdown.is_local_endpoint_url(url):
        return
    raise _lockdown_error()


def _endpoint_may_run(endpoint) -> bool:
    """An older endpoint setting can stand in for a model: under Privacy Lockdown only a local one."""
    import privacy_lockdown

    url = getattr(endpoint, "url", None) if endpoint is not None else None
    if not url:
        return False
    return not privacy_lockdown.is_privacy_lockdown_enabled() or privacy_lockdown.is_local_endpoint_url(url)


def _lockdown_error() -> "LLMPrivacyLockdownError":
    import privacy_lockdown

    return LLMPrivacyLockdownError(privacy_lockdown.disabled_message("Hosted models"))


def _locked_out(slug: Optional[str]) -> bool:
    """Under Privacy Lockdown, a saved choice of a hosted model (a connection, a plan, Stimma Cloud) can't run."""
    import privacy_lockdown

    if not slug or slug in ("auto", "local") or not privacy_lockdown.is_privacy_lockdown_enabled():
        return False
    if _is_cloud_choice(slug):
        return True
    provider = _provider_for_model_slug(slug)
    return provider is not None and provider.kind != "local"


async def _local_instead(role: str, excluded: str) -> Optional[str]:
    """What a hosted choice runs on under Privacy Lockdown, the way any choice that can't run yields.

    The role's slot model when it can run, else what Automatic picks (local
    models only under lockdown), else the configured local endpoint
    (``local``). None when nothing local exists.
    """
    slot = _slot_instead(role, excluded)
    if slot not in ("auto", "local"):
        return slot
    automatic = await resolve_auto_slug(role)
    if automatic and automatic != "auto":
        return automatic
    role_config = _wire_role_config(role)
    if role_config and _endpoint_may_run(role_config.endpoint):
        return "local"
    return None


async def _get_effective_llm_config_inner(
    role: str,
    project_id: Optional[int] = None,
) -> LLMEffectiveConfig:
    """Get the effective LLM config for a settings role.

    This is the main entry point for the surfaces that have no per-chat model
    selection to honor: background work, the ToolView assistant, flow bodies
    with no captured model. The role's slug resolves project -> profile -> auto,
    then the slug resolves to a concrete endpoint.

    Args:
        role: A settings role ('quick_task', 'tool_assistant', 'chat', 'flow').
            The wire roles 'agent' / 'agent-fast' are still accepted so older
            call sites and stored flow programs keep working.
        project_id: Project whose override should win, when the caller has one.

    Raises:
        LLMUnavailableError: If no usable backend can be resolved.
    """
    try:
        return await _resolve_role_llm_config(role, project_id)
    except LLMUnavailableError:
        # When the saved selection can't resolve — e.g. a cloud model while
        # signed out — any working configured model beats failing the feature.
        fallback = _fallback_provider_model_config(role=role)
        if fallback:
            return fallback
        role_config = _wire_role_config(role)
        if role_config and _endpoint_may_run(role_config.endpoint):
            return role_config.endpoint
        raise


def _wire_role_config(role: str):
    """The legacy `settings.llms` entry for a role, or None if absent."""
    try:
        return get_settings().get_llm_role_config(_wire_role(role))
    except ValueError:
        return None


async def _resolve_role_llm_config(
    role: str,
    project_id: Optional[int] = None,
) -> LLMEffectiveConfig:
    acceptance_config = _acceptance_llm_config(role)
    if acceptance_config:
        return acceptance_config

    selected_slug = await resolve_role_model_slug(role, project_id)
    if _locked_out(selected_slug):
        # A hosted choice with nothing local to run instead.
        raise _lockdown_error()
    effort = await resolve_role_effort(role, project_id)

    provider_config = _get_provider_model_config(selected_slug, role=role, effort=effort)
    if provider_config:
        return provider_config
    provider = _provider_for_model_slug(selected_slug)
    if provider:
        raise _provider_unavailable_error(provider, selected_slug)

    role_config = _wire_role_config(role)

    if selected_slug == "local":
        if role_config and _endpoint_may_run(role_config.endpoint):
            return role_config.endpoint
        if role_config and role_config.endpoint and role_config.endpoint.url:
            raise _lockdown_error()   # the older endpoint setting is a hosted service
        raise LLMNotConfiguredError(
            "No local model is set up. Add one in Settings > AI connections.",
            code="llm_local_missing",
        )

    if selected_slug.startswith("stimma:"):
        if not cloud_chat_enabled():
            raise _cloud_chat_off_error()
        cloud_config = await _get_stimma_cloud_config(
            _resolve_catalog_alias(selected_slug, _wire_role(role)),
            model_slug=selected_slug,
            max_context_tokens=get_max_context_tokens(selected_slug),
            settings_role=role,
            effort=effort,
        )
        if cloud_config:
            return cloud_config
        await _raise_cloud_llm_error(model_slug=selected_slug)

    # `auto` reaching here means the tiering heuristic found nothing to choose
    # from: no cloud, no enabled provider model. The legacy endpoint pair is the
    # last place a working model can be hiding.
    if role_config and _endpoint_may_run(role_config.endpoint):
        return role_config.endpoint

    _raise_no_llm_error()


async def _get_stimma_cloud_config(
    role: str,
    *,
    model_slug: Optional[str] = None,
    max_context_tokens: Optional[int] = None,
    settings_role: str = "agent",
    effort: Optional[str] = None,
) -> Optional[LLMEndpointConfig]:
    """Get Stimma Cloud LLM configuration.

    Args:
        role: The LLM role to use as the model name (already alias-resolved).
        max_context_tokens: Context window stamped onto the returned config.
            Caller is expected to resolve this from the catalog slug before
            dispatching to alias; defaults to the cap when not provided.

    Returns:
        LLMEndpointConfig for Stimma Cloud, or None if not authenticated
    """
    from privacy_lockdown import is_privacy_lockdown_enabled

    if is_privacy_lockdown_enabled():
        log.debug("stimma cloud config skipped in Privacy Lockdown", role=role)
        return None

    from firebase_auth import get_valid_id_token

    settings = get_settings()

    try:
        id_token = await get_valid_id_token()
        if not id_token:
            log.debug("no valid id token for stimma cloud", role=role)
            return None

        # Skip cloud when the account has no balance (cloud will reject) so
        # 'auto' can fall through to a configured local endpoint.
        from auth_storage import load_auth_state
        auth_state = load_auth_state()
        if auth_state and (auth_state.get('credits') or 0) <= 0:
            log.debug("account has no balance, skipping cloud config", role=role)
            return None

        # Construct the Stimma Cloud LLM endpoint
        base_url = settings.cloud.base_url
        llm_url = f"{base_url}/api/llm/v1"

        log.debug("using stimma cloud llm", role=role, endpoint=llm_url)

        return LLMEndpointConfig(
            url=llm_url,
            max_output_tokens=(_lookup_catalog(model_slug or role) or {}).get("max_output_tokens"),
            model=role,  # alias (e.g. 'agent', 'agent-max')
            api_key=id_token,
            max_context_tokens=max_context_tokens if max_context_tokens is not None else MAX_CONTEXT_CAP,
            **_model_prompt_fields(model_slug or role),
            **_cloud_reasoning_fields(model_slug or role, role=settings_role, effort=effort),
        )
    except Exception as e:
        log.error("failed to get stimma cloud config", role=role, error=str(e))
        return None


def resolve_chat_effort(
    chat_effort: Optional[str],
    project_effort: Optional[str],
    profile_effort: Optional[str] = None,
) -> Optional[str]:
    """Three-level effort resolution: chat -> project -> profile.

    Mirrors resolve_chat_model_slug exactly. None at every level means nobody
    pinned one, so the `chat` role's intent decides once the model is known.
    """
    if profile_effort is None:
        profile_effort = get_settings().get_role_effort("chat")
    return chat_effort or project_effort or profile_effort


def resolve_chat_model_slug(
    chat_model_slug: Optional[str],
    project_default_slug: Optional[str],
    profile_default: Optional[str] = None,
) -> str:
    """Three-level default resolution: chat -> project -> profile.

    ``profile_default`` defaults to the current profile's ``chat`` setting;
    passing it explicitly is for callers that already read it. The result may be
    ``auto``, which the config resolvers turn into a concrete model.

    Privacy Lockdown excludes hosted models, so a saved cloud slug must behave
    like ``auto``.  ``auto`` still respects the normal resolver order and uses
    the configured local endpoint without contacting Stimma Cloud.
    """
    if profile_default is None:
        profile_default = get_settings().get_role_model_slug("chat")
    # A saved choice that cannot run as saved (a Cloud chat model while they are
    # off, a connection that was removed or turned off) continues on the next
    # choice down for this run only. The saved choice itself is never rewritten:
    # turning Cloud chat back on, or reconnecting, brings it straight back.
    levels = (chat_model_slug, project_default_slug, profile_default)
    slug = normalize_model_slug(
        next((level for level in levels if level and not pinned_slug_falls_through(level)), None)
        or 'auto'
    )

    from privacy_lockdown import is_privacy_lockdown_enabled

    if is_privacy_lockdown_enabled() and slug not in {'auto', 'local'}:
        settings = get_settings()
        for provider in getattr(settings, "llm_providers", []):
            if provider.kind == "local" and any(model.id == slug for model in provider.models):
                return slug
        return 'auto'
    return slug


# Client-side cap on context window, applied regardless of what the cloud
# advertises. Models can exceed this (Claude 1M, GPT 400k), but Stimma's
# agent workflows don't need more than 256k and capping keeps latency and
# cost predictable.
MAX_CONTEXT_CAP = 256_000

# Conservative default when we have no catalog info at all (unknown slug,
# cloud unreachable before first fetch).
_FALLBACK_CONTEXT = 128_000


# Cache of cloud model catalog entries (fetched from stimma cloud).
# Format: {slug: {agent_model: str, agent_fast_model: str, max_context_tokens: int}}
_catalog_cache: dict[str, dict] = {}

# Built-in fallback mappings so resolution works even before the cloud catalog
# is fetched. Must be kept in sync with MODEL_CATALOG in stimma-cloud config.ts.
_BUILTIN_CATALOG: dict[str, dict] = {
    'stimma:minimax-m3': {
        'agent_model': 'stimma:minimax-m3',
        'agent_fast_model': 'stimma:minimax-m3',
        'max_context_tokens': 512_000,
        'reasoning': {
            'mode': 'optional',
            'levels': ['off', 'high'],
            'default': 'high',
            'quick_task': 'off',
        },
    },
    'default':   {'agent_model': 'agent', 'agent_fast_model': 'agent-fast', 'max_context_tokens': 262_144},
    'agent-max': {'agent_model': 'agent-max', 'agent_fast_model': 'agent-fast', 'max_context_tokens': 262_144},
}


def set_catalog_cache(entries: list[dict]) -> None:
    """Update the cached catalog entries (called by models route)."""
    global _catalog_cache
    _catalog_cache = {
        e['slug']: {
            # Default to the slug, never to a role name: a catalog row missing
            # its role key must still resolve to a model. Defaulting to "agent"
            # / "agent-fast" put a routing alias on the wire as if it were a
            # model, which the provider rejects.
            'agent_model': e.get('agent_model') or e['slug'],
            'agent_fast_model': e.get('agent_fast_model') or e['slug'],
            'max_context_tokens': int(e.get('max_context_tokens') or _FALLBACK_CONTEXT),
            'max_output_tokens': e.get('max_output_tokens'),
            'reasoning': e.get('reasoning') or {},
            'is_default': bool(e.get('is_default')),
            # The name the user sees in the model picker. Anything reporting
            # which model is answering has to use this — the resolved alias
            # (`agent-opus`) is a routing detail and means nothing to a reader.
            'name': e.get('name') or '',
            'canonical_model_id': e.get('canonical_model_id') or '',
            # Needed by the `auto` tiering heuristic, which draws a coherent
            # lineup from one vendor family.
            'model_vendor': e.get('model_vendor') or '',
        }
        for e in entries
    }


def model_display_name(slug: Optional[str]) -> Optional[str]:
    """Human-readable name for a model slug, as shown in the model picker.

    Falls back to the user-facing part of the slug when the catalog has no entry
    — a provider-qualified id is still far more legible than the routing alias
    that ends up in ``LLMEndpointConfig.model``.
    """
    if not slug:
        return None
    entry = _lookup_catalog(slug) or {}
    name = entry.get('name')
    if name:
        return name
    for provider in getattr(get_settings(), 'llm_providers', []):
        for model in getattr(provider, 'models', []) or []:
            if model.id == slug:
                return getattr(model, 'name', None) or model.id
    if slug in ('auto', 'local'):
        return None
    return slug.split(':', 1)[-1] or slug


def get_known_catalog_slugs() -> set[str]:
    """Return cloud model slugs known from the live cache or built-in fallback."""
    return set(_BUILTIN_CATALOG.keys()) | set(_catalog_cache.keys())


def _lookup_catalog(slug: str) -> Optional[dict]:
    """Look up a catalog entry by slug (live cache first, then built-ins)."""
    return _catalog_cache.get(slug) or _BUILTIN_CATALOG.get(slug)


def _cloud_reasoning_fields(
    model_slug: str, *, role: str = "agent", effort: Optional[str] = None
) -> dict:
    entry = _lookup_catalog(model_slug) or {}
    reasoning = entry.get("reasoning") or {}
    levels = reasoning.get("levels") or []
    if not levels:
        return {}
    requested_level = _resolve_level(
        role,
        effort=effort,
        levels=levels,
        default=reasoning.get("default"),
        quick_task_level=reasoning.get("quick_task"),
        slug=model_slug,
    )
    level = requested_level if requested_level in levels else reasoning.get("default")
    if level not in levels:
        level = levels[0]
    return {
        "model_route_id": model_slug,
        "provider_kind": "stimma",
        "reasoning_level": level,
        "reasoning_default": reasoning.get("default"),
        "reasoning_quick_task": reasoning.get("quick_task"),
        "reasoning_control": "stimma_normalized",
        "reasoning_wire_levels": {item: item for item in levels},
    }


def _model_prompt_fields(model_slug: str) -> dict:
    prompt = getattr(get_settings(), "llm_model_prompts", {}).get(model_slug)
    if not prompt:
        return {"content_policy_enabled": True, "extra_system_prompt": ""}
    return {
        "content_policy_enabled": prompt.content_policy_enabled,
        "extra_system_prompt": prompt.extra_system_prompt,
    }


def get_max_context_tokens(model_slug: Optional[str]) -> int:
    """Return the (capped) context window for a catalog slug.

    Unknown or missing slugs fall through to a conservative default. The
    client-side cap (MAX_CONTEXT_CAP) is always applied — cloud can advertise
    more but we won't use it.
    """
    if not model_slug:
        return min(MAX_CONTEXT_CAP, _FALLBACK_CONTEXT)
    entry = _lookup_catalog(model_slug)
    raw = (entry or {}).get('max_context_tokens') or _FALLBACK_CONTEXT
    return min(MAX_CONTEXT_CAP, int(raw))


def _resolve_catalog_alias(slug: str, role: str) -> str:
    """Look up the model name for a catalog slug + wire role.

    Checks the live cache first (populated from cloud), then falls back
    to built-in mappings.

    The catalog spells its keys ``agent_model`` / ``agent_fast_model``, while the
    wire role is ``agent-fast`` — so the hyphen has to be normalized. Without
    that, every fast-role call missed the lookup and fell through to sending the
    literal string "agent-fast" as the model, which the provider rejects once
    reasoning fields ride along with it.
    """
    key = f"{role.replace('-', '_')}_model"
    entry = _lookup_catalog(slug)
    if entry:
        return entry.get(key, slug)
    # Unknown slug — try using it as a direct alias
    return slug


def auto_candidates(*, cloud_available: bool) -> list[ModelCandidate]:
    """Every model `auto` is allowed to choose from right now.

    Cloud models are included only when the caller has established that cloud is
    actually usable (authenticated, funded, not in Privacy Lockdown) — offering a
    model we cannot reach would make `auto` resolve to a dead selection. Local
    providers are always eligible; remote ones are dropped under lockdown, the
    same rule resolve_chat_model_slug applies.
    """
    from privacy_lockdown import is_privacy_lockdown_enabled

    lockdown = is_privacy_lockdown_enabled()
    candidates: list[ModelCandidate] = []
    routes: list[tuple[str, Optional[str], str]] = []

    if cloud_available and not lockdown:
        for slug, entry in {**_BUILTIN_CATALOG, **_catalog_cache}.items():
            # Built-in fallback rows keyed by bare alias ('opus', 'sonnet') are
            # routing shims, not selectable models.
            if not slug.startswith("stimma:"):
                continue
            candidates.append(ModelCandidate(
                slug=slug,
                name=entry.get("name") or slug,
                vendor=entry.get("model_vendor"),
                model_id=(entry.get("canonical_model_id") or slug),
            ))
            routes.append((slug, entry.get("canonical_model_id"), STIMMA_ROUTE))

    for provider in getattr(get_settings(), "llm_providers", []):
        if provider.deleted_at or not provider.enabled or provider.last_test_passed is False:
            continue
        if lockdown and provider.kind != "local":
            continue
        plan_tiers = _plan_tiers(provider)
        for model in provider.models:
            if not provider.model_available(model):
                continue
            candidates.append(ModelCandidate(
                slug=model.id,
                name=model.name or model.model_id,
                vendor=model.model_vendor,
                model_id=model.model_id,
                tier=plan_tiers.get(model.model_id),
            ))
            routes.append((model.id, canonical_model_id(provider.kind, model.model_id), provider.kind))

    # One model reachable two ways is one candidate, on the route the picker
    # leads with: otherwise `auto` can spend credits the user's own key covers.
    shadowed = shadowed_routes(routes)
    return [candidate for candidate in candidates if candidate.slug not in shadowed]


def _plan_tiers(provider) -> dict[str, Optional[str]]:
    """{model id: tier} for a plan run by its own program (Claude, Antigravity); empty otherwise.

    The plan's own defaults decide what `auto` takes from it: its Agent default
    sits in the deep tier, its Fast default in the fast tier, and every other
    model in between, so the slots land on the plan's defaults (Opus and Haiku,
    Neon and Hydrogen) whatever their names say.
    """
    from ai_connections.picker import is_program_kind, saved_models

    if not is_program_kind(provider.kind):
        return {}
    from model_tiers import BALANCED, DEEP, FAST

    tiers: dict[str, Optional[str]] = {}
    for model in saved_models(provider.kind, provider):
        roles = {role for role in model.default_for if role in ("agent", "fast")}
        tiers[model.id] = (DEEP if roles == {"agent"} else FAST if roles == {"fast"}
                           else None if roles else BALANCED)
    return tiers


async def _cloud_is_available() -> bool:
    """True when this profile uses Stimma Cloud chat and a call would succeed."""
    from privacy_lockdown import is_privacy_lockdown_enabled

    if is_privacy_lockdown_enabled() or not cloud_chat_enabled():
        return False
    try:
        from firebase_auth import get_valid_id_token
        if not await get_valid_id_token():
            return False
    except Exception:  # noqa: BLE001 — treat any auth failure as "no cloud"
        return False
    from auth_storage import load_auth_state
    auth_state = load_auth_state()
    return not (auth_state and (auth_state.get('credits') or 0) <= 0)


def _settings_role(role: str) -> str:
    """Map any role (settings or wire) onto a settings role for tier lookup."""
    if role in ROLE_TIERS:
        return role
    return "quick_task" if _is_quick(role) else "chat"


async def ensure_catalog_cache() -> None:
    """Populate the cloud catalog if `auto` is about to choose without one.

    The cache is normally filled as a side effect of the models route, which
    means any resolution that happens before the client asks for the model list
    sees only _BUILTIN_CATALOG — one cloud model. `auto` would then pick that
    one model no matter what the install actually has. Fetching here costs one
    request per backend lifetime and only on installs that have cloud at all.
    """
    if _catalog_cache:
        return
    try:
        import httpx
        from cloud_runtime import with_cloud_access_headers
        from firebase_auth import get_valid_id_token

        id_token = await get_valid_id_token()
        if not id_token:
            return
        url = f"{get_settings().cloud.base_url}/api/llm/v1/models"
        async with httpx.AsyncClient() as client:
            response = await client.get(
                url,
                headers=with_cloud_access_headers({"Authorization": f"Bearer {id_token}"}),
                timeout=10.0,
            )
        if response.status_code == 200:
            set_catalog_cache(response.json().get("data", []))
    except Exception as e:  # noqa: BLE001 — a cold catalog is not fatal
        log.warning("failed to warm model catalog", error=str(e))


async def resolve_auto_slug(role: str) -> Optional[str]:
    """The concrete model `auto` means for a role on this install right now."""
    cloud_available = await _cloud_is_available()
    if cloud_available:
        await ensure_catalog_cache()
    candidates = auto_candidates(cloud_available=cloud_available)
    return select_auto_model(candidates, _settings_role(role))


async def resolve_role_model_slug(
    role: str,
    project_id: Optional[int] = None,
    *,
    project_slug: Optional[str] = None,
) -> str:
    """Resolve a settings role to a concrete slug: project -> profile -> auto.

    ``project_slug`` lets a caller that already has the project row pass the
    override in instead of paying for a second query; ``project_id`` makes the
    lookup here. Passing neither resolves at profile level, which is correct for
    the surfaces that genuinely have no project (ingestion, share).
    """
    if project_slug is None and project_id is not None:
        project_slug = await _project_role_slug(role, project_id)
    if pinned_slug_falls_through(project_slug):
        # As in a chat: a project choice that can't run now yields to the profile's.
        project_slug = None

    slug = project_slug or get_settings().get_role_model_slug(role)
    slug = normalize_model_slug(slug) or "auto"
    if _locked_out(slug):
        # Under Privacy Lockdown a hosted choice yields to a local one; with
        # nothing local it stays, and running it reports the lockdown.
        slug = await _local_instead(role, slug) or slug

    if slug not in ("auto", "local"):
        # Fast path: a saved provider model is verifiable from memory. Checking
        # it first keeps a local-only install off the network — this runs on
        # every captioned image, and a cloud auth probe per quick task would be
        # a real cost for someone who has no cloud.
        if _get_provider_model_config(slug, role=role):
            return slug
        # A saved slug the install can no longer reach — a cloud model after
        # signing out, a provider that was deleted — must not be reported or
        # used as if it were live. Fall through to automatic selection, which is
        # what actually happens downstream anyway; agreeing here keeps the
        # settings UI showing the model that will really be called.
        cloud_available = await _cloud_is_available()

        # Until the live catalog has been fetched, the only cloud models we know
        # about are the compiled-in fallbacks — so "not in the candidate list"
        # says nothing about a cloud slug. Downgrading here would silently move
        # a freshly-started backend off the user's chosen model for every
        # caption and flow step until something happens to fetch the catalog.
        if slug.startswith("stimma:") and cloud_available and not _catalog_cache:
            return slug

        candidates = auto_candidates(cloud_available=cloud_available)
        if any(candidate.slug == slug for candidate in candidates):
            return slug
        if not candidates:
            # Nothing to switch to (legacy endpoint pair only) — leave the saved
            # selection alone and let the endpoint fallback handle it.
            return slug
        return select_auto_model(candidates, _settings_role(role)) or slug

    if slug == "local":
        return slug
    return await resolve_auto_slug(role) or "auto"


PROJECT_ROLE_COLUMNS = {
    "quick_task": "quick_task_model_slug",
    "tool_assistant": "tool_assistant_model_slug",
    "chat": "chat_model_slug",
    "flow": "flow_model_slug",
}

PROJECT_EFFORT_COLUMNS = {
    "quick_task": "quick_task_effort",
    "tool_assistant": "tool_assistant_effort",
    "chat": "chat_effort",
    "flow": "flow_effort",
}

# A project overrides a slot, not a role. Each slot reads its own role's column
# first and, when that is empty, the column an older per-role override used.
PROJECT_SLOT_ROLES = {"agent": ("chat", "flow"), "fast": ("quick_task", "tool_assistant")}


def project_slot_columns(role: str, columns: dict[str, str]) -> tuple[str, ...]:
    """The project columns (from ``columns``) that hold ``role``'s slot override, in order."""
    return tuple(columns[r] for r in PROJECT_SLOT_ROLES[slot_for_role(role)])


async def read_project_slot(
    session, project_id: Optional[int], role: str
) -> tuple[Optional[str], Optional[str]]:
    """A project's (model slug, effort) override for ``role``'s slot.

    The one reader every caller uses, so a chat, a flow and the settings screen
    agree on what a project set: the slot's main column first, then the column
    an older per-role override used. ``(None, None)`` when nothing is set or the
    project is gone.
    """
    if project_id is None:
        return None, None
    from database import Project
    from sqlalchemy import select

    model_columns = project_slot_columns(role, PROJECT_ROLE_COLUMNS)
    effort_columns = project_slot_columns(role, PROJECT_EFFORT_COLUMNS)
    columns = model_columns + effort_columns
    row = (await session.execute(
        select(*(getattr(Project, c) for c in columns)).where(
            Project.id == project_id, Project.deleted_at.is_(None))
    )).first()
    if not row:
        return None, None
    values = dict(zip(columns, row))
    return (
        next((values[c] for c in model_columns if values[c]), None),
        next((values[c] for c in effort_columns if values[c]), None),
    )


async def resolve_role_effort(
    role: str,
    project_id: Optional[int] = None,
    *,
    project_effort: Optional[str] = None,
) -> Optional[str]:
    """Resolve a role's pinned reasoning effort: project -> profile -> None.

    None means "no one pinned one", which leaves the choice to the role's intent
    (model_tiers.ROLE_EFFORTS) once the model — and therefore its ladder — is
    known. Effort can't be resolved to a level here because two models rarely
    offer the same levels.
    """
    if role not in ROLE_TIERS:
        return None
    # The Fast slot (quick_task / tool_assistant) is Stimma-managed so interactive
    # quick tasks never inherit a stale or high effort override.
    if slot_for_role(role) == "fast":
        return None
    if project_effort is None and project_id is not None:
        project_effort = await _project_role_effort(role, project_id)
    if project_effort:
        return project_effort
    return get_settings().get_role_effort(role)


async def _project_role_effort(role: str, project_id: int) -> Optional[str]:
    """A project's effort override for a role's slot, or None. Never fails a caller."""
    return (await _project_slot(role, project_id))[1]


async def _project_role_slug(role: str, project_id: int) -> Optional[str]:
    """A project's model override for a role's slot, or None. Never fails a caller."""
    return (await _project_slot(role, project_id))[0]


async def _project_slot(role: str, project_id: int) -> tuple[Optional[str], Optional[str]]:
    """``read_project_slot`` in its own session. An override lookup must never break a run."""
    try:
        from core.profile_context import get_current_profile
        from database_registry import get_database_registry

        db = get_database_registry().get_database(get_current_profile())
        async with db.async_session_maker() as session:
            return await read_project_slot(session, project_id, role)
    except Exception:  # noqa: BLE001 — an override lookup must never break a run
        log.debug("project override lookup failed", role=role,
                  project_id=project_id, exc_info=True)
        return None, None


def _resolve_level(
    role: str,
    *,
    effort: Optional[str],
    levels: list,
    default: Optional[str],
    quick_task_level: Optional[str],
    slug: Optional[str],
) -> Optional[str]:
    """Pick the reasoning level one call runs at.

    A pinned effort wins, but only if this model has that rung — a level saved
    against one model must never be forced onto another that doesn't offer it.
    Otherwise the role seeds from the model's own declared cheap/normal levels.

    Wire roles keep the older behavior so the chat path and the endpoint-test
    screen are unaffected: ``agent-fast`` runs at the model's quick-task level,
    ``agent`` at the globally saved per-model level.
    """
    if effort and effort in levels:
        return effort
    if role in ROLE_TIERS:
        # Nothing pinned (or a pin this model has no rung for): start from what
        # the model itself calls cheap/normal for this kind of work.
        return seed_effort(role, levels, default, quick_task_level)
    if role == "agent-fast":
        return quick_task_level
    if slug:
        return get_settings().llm_reasoning_levels.get(slug, default)
    return default


def _get_provider_model_config(
    model_slug: Optional[str],
    *,
    role: str = "agent",
    effort: Optional[str] = None,
) -> Optional[LLMEndpointConfig]:
    if not model_slug:
        return None
    settings = get_settings()
    for provider in getattr(settings, "llm_providers", []):
        if provider.deleted_at or not provider.enabled or provider.last_test_passed is False:
            continue
        for model in provider.models:
            if model.id != model_slug or not provider.model_available(model):
                continue
            reasoning = model.reasoning
            selected_level = _resolve_level(
                role,
                effort=effort,
                levels=reasoning.levels,
                default=reasoning.default,
                quick_task_level=reasoning.quick_task,
                slug=model.id,
            )
            if selected_level not in reasoning.levels:
                selected_level = (
                    reasoning.default
                    if reasoning.default in reasoning.levels
                    else (reasoning.levels[0] if reasoning.levels else None)
                )
            return LLMEndpointConfig(
                url=provider.base_url,
                model=model.model_id,
                api_key=provider.api_key,
                max_context_tokens=min(MAX_CONTEXT_CAP, model.max_context_tokens),
                server_context_tokens=model.max_context_tokens,
                max_output_tokens=model.max_output_tokens,
                content_policy_enabled=model.content_policy_enabled,
                extra_system_prompt=model.extra_system_prompt.strip(),
                extra_body=model.extra_body,
                provider_kind=provider.kind,
                detected_runtime=model.detected_runtime,
                model_route_id=model.id,
                reasoning_level=selected_level,
                reasoning_default=reasoning.default,
                reasoning_quick_task=reasoning.quick_task,
                reasoning_control=reasoning.control,
                reasoning_wire_levels=reasoning.wire_levels,
            )
    return None


def _provider_unavailable_error(provider, model_slug: str) -> "LLMUnavailableError":
    model = next((m for m in provider.models if m.id == model_slug), None)
    if model is not None and not model.served and provider.last_test_passed is not False:
        return LLMUnavailableError(
            f"{provider.name} no longer serves {model.name or model.model_id}. "
            "Choose another model or update it in Settings > AI connections.",
            code="llm_provider_unavailable",
        )
    return LLMUnavailableError(
        f"{provider.name} is unavailable. Check it in Settings > AI connections or choose another model.",
        code="llm_provider_unavailable",
    )


def _provider_for_model_slug(model_slug: Optional[str]):
    if not model_slug:
        return None
    for provider in getattr(get_settings(), "llm_providers", []):
        if any(model.id == model_slug for model in provider.models):
            return provider
    return None


def _fallback_provider_model_config(
    *, role: str = "agent", effort: Optional[str] = None
) -> Optional[LLMEndpointConfig]:
    """First enabled, working provider model, for when the saved selection
    can't resolve. A single configured model should be used without making the
    user pick it explicitly. Remote providers are excluded during Privacy
    Lockdown, matching resolve_chat_model_slug."""
    from privacy_lockdown import is_privacy_lockdown_enabled

    lockdown = is_privacy_lockdown_enabled()
    for provider in getattr(get_settings(), "llm_providers", []):
        if provider.deleted_at or not provider.enabled or provider.last_test_passed is False:
            continue
        if lockdown and provider.kind != "local":
            continue
        models = [model for model in provider.models if provider.model_available(model)]
        plan_tiers = _plan_tiers(provider)
        if plan_tiers:
            # A plan's own model for this role's slot first (its Fast default for quick work).
            wanted = ROLE_TIERS.get(_settings_role(role))
            models.sort(key=lambda m: plan_tiers.get(m.model_id) != wanted)
        if models:
            return _get_provider_model_config(models[0].id, role=role, effort=effort)
    return None


def _slot_instead(role: str, excluded: str) -> str:
    """The role's slot model, to run in place of ``excluded`` (a model that can't run now); else ``auto``."""
    slot = normalize_model_slug(
        get_settings().get_role_model_slug(role if role in ROLE_TIERS else _settings_role(role)))
    if not slot or slot == excluded or pinned_slug_falls_through(slot):
        return 'auto'
    return slot


def _model_gone_error(model_slug: str) -> "LLMUnavailableError":
    prefix = model_slug.split(":", 1)[0]
    provider = next((p for p in getattr(get_settings(), "llm_providers", [])
                     if p.id == prefix and not p.deleted_at), None)
    if provider is not None:
        message = f"{provider.name} no longer offers this model. Choose another model."
    else:
        message = "This model isn't connected anymore. Choose another model."
    return LLMUnavailableError(message, code="llm_provider_unavailable")


async def _get_chat_llm_config_inner(
    model_slug: Optional[str],
    role: str = 'agent',
    effort: Optional[str] = None,
    *,
    instead_of: Optional[str] = None,
) -> LLMEffectiveConfig:
    """Get LLM config for a chat message, respecting per-chat model selection.

    Args:
        model_slug: The resolved model slug (after default inheritance).
                    'auto' resolves against what's installed, 'local' means the
                    configured local endpoint, anything else names a model.
        role: A settings role, or the wire roles 'agent' / 'agent-fast'. Only
            affects reasoning level and the cloud alias, not which model is used.
        instead_of: Set when this resolution already stands in for a model
            that can't run; nothing yields a second time.

    Returns:
        Config object with get_model(), get_api_key(), get_api_base() methods

    Raises:
        LLMUnavailableError: If no valid config is available
    """
    acceptance_config = _acceptance_llm_config(role)
    if acceptance_config:
        return acceptance_config

    model_slug = normalize_model_slug(model_slug) or 'auto'

    if _locked_out(model_slug):
        # A named hosted model (a flow's or a project's model) runs on a local
        # one under Privacy Lockdown; with nothing local, the lockdown error.
        instead = None if instead_of is not None else await _local_instead(role, model_slug)
        if instead is None:
            raise _lockdown_error()
        return await _get_chat_llm_config_inner(instead, role=role, effort=effort, instead_of=model_slug)

    provider_config = _get_provider_model_config(model_slug, role=role, effort=effort)
    if provider_config:
        return provider_config
    provider = _provider_for_model_slug(model_slug)
    if provider:
        raise _provider_unavailable_error(provider, model_slug)

    if model_slug == 'auto':
        # `auto` in a chat means the same thing it means in Settings: the best
        # available model for this role, tier-matched against what's installed.
        auto_slug = await resolve_auto_slug(role)
        if auto_slug and auto_slug != 'auto':
            return await _get_chat_llm_config_inner(auto_slug, role=role, effort=effort,
                                                    instead_of=instead_of or 'auto')
        role_config = _wire_role_config(role)
        if role_config and _endpoint_may_run(role_config.endpoint):
            return role_config.endpoint
        fallback = _fallback_provider_model_config(role=role, effort=effort)
        if fallback:
            return fallback
        if not cloud_chat_enabled():
            # Credits don't bring chat back here; a connected AI does.
            raise LLMNotConfiguredError("Connect your AI in Settings > AI connections.")
        await _raise_cloud_llm_error()

    if model_slug == 'local':
        role_config = _wire_role_config(role)
        if role_config and _endpoint_may_run(role_config.endpoint):
            return role_config.endpoint
        if role_config and role_config.endpoint and role_config.endpoint.url:
            raise _lockdown_error()   # the older endpoint setting is a hosted service
        raise LLMNotConfiguredError(
            "No local model is set up. Add one in Settings > AI connections.",
            code="llm_local_missing",
        )

    if not _is_cloud_choice(model_slug) or not cloud_chat_enabled():
        # A model no connection lists (retired by a refresh of its plan's list,
        # or its connection removed) is never sent to Stimma Cloud, and a Cloud
        # model saved earlier (a chat or project choice) can't
        # run while Cloud chat models are off. Either runs on this role's slot
        # instead, chosen once with this model left out; a second miss fails.
        if instead_of is not None:
            raise _model_gone_error(model_slug) if not _is_cloud_choice(model_slug) else _cloud_chat_off_error()
        return await _get_chat_llm_config_inner(_slot_instead(role, model_slug), role=role, effort=effort,
                                                instead_of=model_slug)
    # Cloud model — resolve catalog slug to model alias, carry catalog context
    alias = _resolve_catalog_alias(model_slug, _wire_role(role))
    cloud_config = await _get_stimma_cloud_config(
        alias,
        model_slug=model_slug,
        max_context_tokens=get_max_context_tokens(model_slug),
        settings_role=role,
        effort=effort,
    )
    if cloud_config:
        return cloud_config

    await _raise_cloud_llm_error(model_slug=model_slug)


_ephemeral_plan_pacing: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ephemeral_plan_pacing", default=False,
)


def is_ephemeral_plan_pacing() -> bool:
    """Whether the current task is resolving credentials for an ephemeral fork."""
    return _ephemeral_plan_pacing.get()


@contextmanager
def ephemeral_plan_pacing():
    """Enforce plan_pacing holds on the resolved provider immediately before credential hydration."""
    token = _ephemeral_plan_pacing.set(True)
    try:
        yield
    finally:
        _ephemeral_plan_pacing.reset(token)


async def _apply_runtime_credentials(
    config: LLMEffectiveConfig,
) -> LLMEffectiveConfig:
    """Attach a freshly minted access token to ChatGPT-plan routes.

    Every other provider carries a static API key in its config. ChatGPT-plan
    routes deliberately store no key at all: the access token is short-lived
    and minted here per resolution, and the rotating refresh token behind it
    never leaves the OS credential store.
    """
    if getattr(config, "provider_kind", None) != "chatgpt":
        return config
    # No sign-in token is minted for a plan that can't run under Privacy Lockdown.
    refuse_under_lockdown(config)

    check_pacing = _ephemeral_plan_pacing.get()
    if check_pacing:
        from agent_runtime import plan_pacing
        plan_pacing.check("chatgpt")

    import chatgpt_auth

    # The sign-in token is only ever for OpenAI's public API.
    config.url = chatgpt_auth.API_BASE_URL
    try:
        config.api_key = await chatgpt_auth.get_access_token()
    except chatgpt_auth.ChatGPTAuthError as e:
        # Surface the typed reason. Collapsing "plan limit reached" into a
        # generic auth failure would tell the user to sign in again when
        # re-authenticating cannot possibly help.
        if check_pacing:
            from agent_runtime import plan_pacing
            plan_pacing.note("chatgpt", e)
        raise LLMUnavailableError(e.message, code=e.code) from e
    return config


async def get_effective_llm_config(
    role: str,
    project_id: Optional[int] = None,
) -> LLMEffectiveConfig:
    """Get the effective LLM config for a settings role.

    This is the main entry point for the surfaces that have no per-chat model
    selection to honor: background work, the ToolView assistant, flow bodies
    with no captured model.
    """
    return await _apply_runtime_credentials(
        await _get_effective_llm_config_inner(role, project_id)
    )


async def get_chat_llm_config(
    model_slug: Optional[str],
    role: str = 'agent',
    effort: Optional[str] = None,
) -> LLMEffectiveConfig:
    """Get LLM config for a chat message, respecting per-chat model selection."""
    return await _apply_runtime_credentials(
        await _get_chat_llm_config_inner(model_slug, role=role, effort=effort)
    )


def account_ever_had_credits(auth_state: Optional[dict]) -> bool:
    """Whether the signed-in Stimma account has ever held any credits.

    Buying (or redeeming) credits is what opts an account into Stimma-hosted
    LLMs: an account that has EVER had credits stays "configured forever"
    (zero balance = broken, fix by topping up), while one that never had any
    is treated as not configured at all. Accounts synced before the cloud
    reported the flag fall back to configured so nothing disappears on them.
    """
    if not auth_state:
        return False
    ever = auth_state.get('ever_had_credits')
    if ever is None:
        return True
    return bool(ever) or (auth_state.get('credits') or 0) > 0


def _raise_no_llm_error() -> None:
    """Raise the appropriate error based on auth state."""
    from auth_storage import load_auth_state
    auth_state = load_auth_state()
    if auth_state and account_ever_had_credits(auth_state) \
            and (auth_state.get('credits') or 0) <= 0:
        raise LLMInsufficientBalanceError(
            "Your Stimma account has no credits."
        )
    raise LLMNotConfiguredError(
        "No AI is connected. Connect AI in Settings > AI connections."
    )


async def _raise_cloud_llm_error(model_slug: str | None = None) -> None:
    """Raise a typed error for an unavailable explicit cloud selection."""
    from auth_storage import load_auth_state
    from firebase_auth import get_valid_id_token

    auth_state = load_auth_state()
    if auth_state and (auth_state.get("credits") or 0) <= 0:
        raise LLMInsufficientBalanceError(
            "Your Stimma account has no credits."
        )

    try:
        id_token = await get_valid_id_token()
    except Exception:
        id_token = None

    if not id_token:
        raise LLMNotConfiguredError(
            "No AI is available. Connect AI in Settings > AI connections.",
            code="llm_not_logged_in",
        )

    if model_slug:
        raise LLMNotConfiguredError(
            f"Cloud model '{model_slug}' is not available right now.",
            code="llm_cloud_unreachable",
            status_code=503,
        )
    raise LLMNotConfiguredError(
        "Stimma\u2019s cloud cannot be reached. Choose Local or try again later.",
        code="llm_cloud_unreachable",
        status_code=503,
    )


