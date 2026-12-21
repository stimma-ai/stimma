"""
Model catalog routes.

Provides the list of available LLM models for the chat model picker,
merging Stimma Cloud catalog entries with locally configured endpoints.
"""
import asyncio
import os
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from config import (
    get_settings,
    LLMEndpointConfig,
    LLMProviderConfig,
    LLMProviderModelConfig,
    LLMReasoningConfig,
)
from config_writer import patch_global_section
from core.logging import get_logger
from cloud_runtime import with_cloud_access_headers
from model_tiers import seed_effort
from llm_resolver import (
    PROJECT_EFFORT_COLUMNS,
    PROJECT_ROLE_COLUMNS,
    PROJECT_SLOT_ROLES,
    SETTINGS_ROLES,
    get_max_context_tokens,
    normalize_model_slug,
    pinned_slug_falls_through,
    read_project_slot,
    resolve_auto_slug,
    resolve_role_effort,
    resolve_role_model_slug,
    set_catalog_cache,
    slot_for_role,
)
from privacy_lockdown import is_privacy_lockdown_enabled
from llm_model_repoint import repoint_config_selections, repoint_profile_databases
from utils.websocket import ws_manager
from ai_connections.picker import (
    fill_roles,
    is_program_kind,
    roles_without_model,
)
from llm_provider_catalog import (
    FIXED_MODEL_PROVIDERS,
    OAUTH_MODEL_PROVIDERS,
    PROFILED_MODEL_PROVIDERS,
    PROVIDER_DEFAULTS,
    STARTER_MODELS,
    STIMMA_ROUTE,
    branded_models,
    canonical_model_id,
    discovered_model,
    shadowed_routes,
    starter_models,
    starter_role_model,
)

router = APIRouter(prefix="/api/models", tags=["models"])
log = get_logger(__name__)

PUBLIC_CLOUD_FALLBACK_MODELS = {
    "stimma:minimax-m3": "MiniMax M3",
}

REQUIRED_MODEL_PROFILE_SCENARIOS = ("text", "tools", "vision", "thinking", "context")
FIREWORKS_CATALOG_URL = "https://api.fireworks.ai/v1/accounts/fireworks/models"
# Together's models API labels both text-only and multimodal models as `chat`
# and does not expose input modalities. Keep this aligned with the provider's
# serverless Vision catalog; behavioral profiling still verifies each model
# before it can be added.
TOGETHER_VISION_MODEL_IDS = {
    "google/gemma-4-31b-it",
    "minimaxai/minimax-m3",
    "moonshotai/kimi-k2.6",
    "moonshotai/kimi-k2.7-code",
    "qwen/qwen3.5-9b",
    # Starter models.
    "moonshotai/kimi-k3.1-pro",
    "zai-org/glm-5.3-flash",
    "deepseek-ai/deepseek-v4.1-flash-1017",
    "google/gemma-4-26b-a4b-it",
}


class CatalogUnavailable(HTTPException):
    """The provider's model list could not be fetched right now; the key itself was not rejected."""


class ProviderCreateRequest(BaseModel):
    model_config = {"protected_namespaces": ()}
    kind: str
    name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model_ids: Optional[list[str]] = None


class ProviderUpdateRequest(BaseModel):
    model_config = {"protected_namespaces": ()}
    name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    enabled: Optional[bool] = None
    model_ids: Optional[list[str]] = None
    models: Optional[list[dict]] = None
    # Old saved model slug -> the slug of the model replacing it in `models`.
    # Every saved choice of the old model is repointed to the new one.
    replaces: Optional[dict[str, str]] = None


class ProviderModelProfileRequest(BaseModel):
    model_config = {"protected_namespaces": ()}
    model_id: str
    name: Optional[str] = None
    max_context_tokens: Optional[int] = None


def _active_providers() -> list[LLMProviderConfig]:
    return [
        provider for provider in getattr(get_settings(), "llm_providers", [])
        if not provider.deleted_at
    ]


def _provider_display_name(provider: LLMProviderConfig) -> str:
    normalized_name = provider.name.strip().lower()
    generic_local_name = normalized_name in {
        "local llm", "local ai", "local endpoint",
    } or normalized_name.startswith(("local llm ·", "local ai ·", "local endpoint ·"))
    if provider.kind == "local" and generic_local_name:
        # Early provider builds wrote a generic product label into config. A
        # local server is a provider in its own right, so identify it by host.
        return urlparse(provider.base_url).netloc or (
            provider.models[0].name if provider.models else "Model endpoint"
        )
    return provider.name


def _provider_response(provider: LLMProviderConfig) -> dict:
    data = provider.model_dump(exclude={"api_key", "env"})
    data["name"] = _provider_display_name(provider)
    data["api_key_set"] = bool(provider.api_key)
    data["api_key"] = "***" if provider.api_key else None
    if (
        provider.kind == "openrouter"
        and provider.last_test_passed is True
        and not provider.credentials_validated_at
    ):
        data["last_test_passed"] = None
    if provider.kind == "local":
        data["served"] = _served_report(provider)
    return data


# The models each local server advertised at its last discovery, by provider
# id, with the base URL it was asked at. In memory only: it feeds the swap
# offer in Settings and is refilled by every discovery and probe.
_served_cache: dict[str, tuple[str, list[dict]]] = {}


def _remember_discovery(provider: LLMProviderConfig, rows: list[dict]) -> None:
    if provider.kind != "local" or provider.id.endswith("-preview"):
        return
    _served_cache[provider.id] = (provider.base_url, rows)


def _forget_discovery(provider_id: str) -> None:
    _served_cache.pop(provider_id, None)


def _served_report(provider: LLMProviderConfig) -> dict:
    """Saved models the server no longer serves, and served models not added."""
    missing = [
        model.model_id for model in provider.models
        if model.enabled and not model.served
    ]
    unadded = []
    cached = _served_cache.get(provider.id)
    if cached and cached[0] == provider.base_url:
        saved = {model.model_id for model in provider.models}
        for row in _selectable_provider_rows(provider, cached[1]):
            model_id = str(row.get("id") or row.get("name"))
            if model_id in saved:
                continue
            unadded.append({
                "id": model_id,
                "name": str(row.get("name") or model_id),
                "context_length": row.get("context_length"),
            })
    return {"missing": missing, "unadded": unadded}


_provider_broadcasts: set[asyncio.Task] = set()


def _save_providers(
    providers: list[LLMProviderConfig], replaces: Optional[dict[str, str]] = None,
) -> None:
    patch_global_section("llm_providers", [provider.model_dump() for provider in providers])
    # Config reload is file-watcher driven. Keep this process authoritative
    # immediately so a GET following provider creation cannot return the old
    # unconfigured state.
    get_settings().llm_providers = providers
    # Other windows and devices refresh their model lists and provider rows.
    # After a replace, open views holding an old slug follow it to the new one.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        ws_manager.broadcast(
            "llm_providers_updated",
            {"replaces": dict(replaces)} if replaces else {},
            include_profile=False,
        )
    )
    _provider_broadcasts.add(task)
    task.add_done_callback(_provider_broadcasts.discard)


def _mark_served_models(provider: LLMProviderConfig, advertised: set[str]) -> list[str]:
    """Record which saved models the server advertises; return the missing ones.

    A model the server stopped advertising makes only that model unavailable.
    The provider's own status describes the connection.
    """
    missing = []
    for model in provider.models:
        model.served = model.model_id in advertised
        if model.enabled and not model.served:
            missing.append(model.model_id)
    return missing


def _missing_models_detail(missing: list[str]) -> str:
    return f"No longer served: {', '.join(missing)}."


def _validated_models(provider: LLMProviderConfig, rows: list[dict]) -> list[LLMProviderModelConfig]:
    models = [LLMProviderModelConfig.model_validate(row) for row in rows]
    existing_ids = {model.id for model in provider.models}
    seen: set[str] = set()
    for model in models:
        if not model.model_id.strip():
            raise HTTPException(status_code=400, detail="Model ID is required.")
        expected_id = f"{provider.id}:{model.model_id}"
        if model.id != expected_id or model.id in seen:
            raise HTTPException(status_code=400, detail="Model identifier is invalid.")
        seen.add(model.id)
        if model.max_context_tokens < 1024:
            raise HTTPException(status_code=400, detail="Context window is too small.")
        reasoning = model.reasoning
        if not reasoning.levels:
            raise HTTPException(status_code=400, detail="A reasoning level is required.")
        if reasoning.default not in reasoning.levels:
            reasoning.default = reasoning.levels[0]
        # Quick tasks always use the model's minimum advertised level.
        reasoning.quick_task = reasoning.levels[0]
        missing_wire = [level for level in reasoning.levels if level not in reasoning.wire_levels]
        if reasoning.control != "none" and missing_wire:
            raise HTTPException(status_code=400, detail=f"Missing request value for: {missing_wire[0]}.")
        if provider.kind in PROFILED_MODEL_PROVIDERS and model.id not in existing_ids:
            capability_gaps = []
            if "image" not in model.input_modalities:
                capability_gaps.append("vision")
            if not model.supports_tools:
                capability_gaps.append("tools")
            if model.reasoning.mode == "none":
                capability_gaps.append("reasoning")
            if capability_gaps:
                raise HTTPException(
                    status_code=400,
                    detail=_capability_requirement_detail(capability_gaps),
                )
            passed_required = model.last_test_passed is True and all(
                model.last_test_results.get(scenario, {}).get("passed") is True
                for scenario in REQUIRED_MODEL_PROFILE_SCENARIOS
            )
            if not passed_required:
                raise HTTPException(status_code=400, detail="The model must pass its tests before it can be added.")
    return models


def _provider_headers(provider: LLMProviderConfig) -> dict[str, str]:
    if provider.kind == "anthropic":
        return {
            "x-api-key": provider.api_key or "",
            "anthropic-version": "2023-06-01",
        }
    return {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}


def _provider_error_detail(
    response: httpx.Response,
    *,
    models_endpoint: bool = False,
) -> str:
    """Turn common provider failures into concise, actionable UI copy."""
    body = response.text.lower()
    status = response.status_code
    insufficient_funds = (
        "insufficient balance",
        "insufficient credit",
        "insufficient funds",
        "payment required",
        "out of credit",
        "out of funds",
    )
    invalid_key = (
        "incorrect api key",
        "invalid api key",
        "invalid_api_key",
        "invalid bearer",
        "invalid token",
        "authentication failed",
        "unauthorized",
    )

    if status == 402 or any(phrase in body for phrase in insufficient_funds):
        return "This account has insufficient funds."
    if status == 401 or any(phrase in body for phrase in invalid_key):
        return "API key is invalid."
    if status == 429 or "rate limit" in body or "too many requests" in body:
        return "The provider is rate limiting requests. Try again shortly."
    if status == 403:
        return "This key does not have permission to use this provider."
    if status == 404 and models_endpoint:
        return "This server does not have a models endpoint."
    if status >= 500:
        return "The provider is unavailable."
    return "The provider rejected this key."


def _catalog_error(response: httpx.Response, *, models_endpoint: bool = False) -> HTTPException:
    detail = _provider_error_detail(response, models_endpoint=models_endpoint)
    if response.status_code == 429 or response.status_code >= 500:
        return CatalogUnavailable(status_code=400, detail=detail)
    return HTTPException(status_code=400, detail=detail)


def _openrouter_capability_gaps(row: dict) -> list[str]:
    architecture = row.get("architecture") if isinstance(row.get("architecture"), dict) else {}
    input_modalities = {
        str(modality).lower()
        for modality in architecture.get("input_modalities", [])
    }
    supported_parameters = row.get("supported_parameters", [])
    if isinstance(supported_parameters, dict):
        supported_parameters = supported_parameters.keys()
    supported_parameters = {str(parameter).lower() for parameter in supported_parameters}

    gaps = []
    if "image" not in input_modalities:
        gaps.append("vision")
    if "tools" not in supported_parameters:
        gaps.append("tools")
    if not isinstance(row.get("reasoning"), dict):
        gaps.append("reasoning")
    return gaps


def _together_capability_gaps(row: dict) -> list[str]:
    # Together's /models response does not distinguish text-only chat models
    # from the much smaller vision catalog. Only offer the models Together
    # explicitly documents as accepting image input.
    model_id = str(row.get("id") or row.get("name") or "").lower()
    if (
        str(row.get("type") or "").lower() != "chat"
        or model_id not in TOGETHER_VISION_MODEL_IDS
    ):
        return ["vision"]
    return []


def _fireworks_capability_gaps(row: dict) -> list[str]:
    gaps = []
    if not (row.get("supportsImageInput") or row.get("supports_image_input")):
        gaps.append("vision")
    if not (row.get("supportsTools") or row.get("supports_tools")):
        gaps.append("tools")
    # Fireworks' management catalog does not currently expose a reasoning
    # capability. The model profiler verifies reasoning before a model can be
    # added; do not infer it from model IDs or marketing names here.
    return gaps


def _provider_capability_gaps(provider: LLMProviderConfig, row: dict) -> list[str]:
    if provider.kind == "openrouter":
        return _openrouter_capability_gaps(row)
    if provider.kind == "together":
        return _together_capability_gaps(row)
    if provider.kind == "fireworks":
        return _fireworks_capability_gaps(row)
    return []


def _capability_requirement_detail(gaps: list[str]) -> str:
    labels = {"vision": "Vision", "tools": "tools", "reasoning": "reasoning"}
    missing = [labels[gap] for gap in gaps]
    if len(missing) == 1:
        return f"{missing[0].capitalize()} is required."
    return f"{', '.join(missing[:-1])}, and {missing[-1]} are required."


def _require_provider_capabilities(provider: LLMProviderConfig, row: dict) -> None:
    gaps = _provider_capability_gaps(provider, row)
    if gaps:
        raise HTTPException(status_code=400, detail=_capability_requirement_detail(gaps))


def _selectable_provider_rows(provider: LLMProviderConfig, rows: list[dict]) -> list[dict]:
    if provider.kind not in {"openrouter", "together", "fireworks"}:
        return rows
    selectable = [row for row in rows if not _provider_capability_gaps(provider, row)]
    if provider.kind == "fireworks":
        selectable = [
            row for row in selectable
            if row.get("supportsServerless") is True
            and (
                not isinstance(row.get("status"), dict)
                or row["status"].get("code") == "OK"
            )
            and not row.get("deprecationDate")
        ]
    return selectable


def _apply_openrouter_reasoning_metadata(model: LLMProviderModelConfig, row: dict) -> None:
    metadata = row.get("reasoning")
    if not isinstance(metadata, dict):
        return

    effort_order = ["minimal", "low", "medium", "high", "xhigh", "max"]
    advertised = metadata.get("supported_efforts")
    efforts = (
        [level for level in effort_order if level in advertised]
        if isinstance(advertised, list)
        else effort_order
    )
    if not efforts:
        efforts = ["medium"]
    mandatory = metadata.get("mandatory") is True
    levels = efforts if mandatory else ["off", *efforts]
    advertised_default = str(metadata.get("default_effort") or "").lower()
    default = advertised_default if advertised_default in levels else (
        efforts[0] if mandatory else ("medium" if "medium" in levels else efforts[0])
    )
    if metadata.get("default_enabled") is False and not mandatory:
        default = "off"
    model.reasoning = LLMReasoningConfig(
        mode="required" if mandatory else "optional",
        levels=levels,
        default=default,
        quick_task=efforts[0] if mandatory else "off",
        control="openrouter_effort",
        wire_levels={level: ("none" if level == "off" else level) for level in levels},
    )


def _apply_local_profile(
    model: LLMProviderModelConfig,
    scenarios,
    detected,
    provider_kind: str | None = None,
) -> None:
    """Carry the existing local-endpoint profiler into the provider model."""
    tools = scenarios.get("tools")
    vision = scenarios.get("vision")
    model.supports_tools = bool(tools and tools.passed)
    model.input_modalities = ["text", "image"] if vision and vision.passed else ["text"]
    method = getattr(detected, "reasoning_method", None) if detected else None
    mode = getattr(detected, "reasoning_mode", None) if detected else None
    detected_levels = getattr(detected, "reasoning_levels", None) if detected else None
    model.detected_runtime = getattr(detected, "runtime", None) if detected else None
    model.reasoning_output = getattr(detected, "reasoning_output", None) if detected else None
    control = {
        "reasoning_effort": "openai_effort",
        "enable_thinking": "enable_thinking",
        "openrouter": "openrouter_effort",
        "think": "think",
        "reasoning_budget": "reasoning_budget",
    }.get(method, "none")
    if provider_kind == "fireworks" and control == "openai_effort":
        control = "fireworks_effort"
    if model.reasoning_control_source == "manual":
        return
    if mode == "always":
        if control == "openai_effort" and detected_levels:
            levels = list(detected_levels)
            default = "high" if "high" in levels else levels[-1]
            model.reasoning = LLMReasoningConfig(
                mode="required",
                levels=levels,
                default=default,
                quick_task=levels[0],
                control=control,
                wire_levels={level: level for level in levels},
            )
            return
        model.reasoning = LLMReasoningConfig(
            mode="required", levels=["high"], default="high", quick_task="high",
            control=control, wire_levels={"high": True if control in {"enable_thinking", "think"} else "high"},
        )
    elif mode == "toggleable":
        if control == "openai_effort" and detected_levels:
            levels = ["off", *detected_levels]
            default = "high" if "high" in detected_levels else detected_levels[-1]
            model.reasoning = LLMReasoningConfig(
                mode="optional", levels=levels, default=default, quick_task="off",
                control=control,
                wire_levels={level: ("none" if level == "off" else level) for level in levels},
            )
            return
        model.reasoning = LLMReasoningConfig(
            mode="optional", levels=["off", "high"], default="high", quick_task="off",
            control=control,
            wire_levels={
                "off": False if control in {"enable_thinking", "think"} else "none",
                "high": True if control in {"enable_thinking", "think"} else "high",
            },
        )
    else:
        model.reasoning = LLMReasoningConfig(
            mode="none", levels=["off"], default="off", quick_task="off",
            control="none", wire_levels={"off": "off"},
        )


async def _preview_provider(request: ProviderCreateRequest) -> tuple[LLMProviderConfig, list[dict]]:
    if request.kind not in PROVIDER_DEFAULTS:
        raise HTTPException(status_code=400, detail="Unsupported provider type.")
    defaults = PROVIDER_DEFAULTS[request.kind]
    provider = LLMProviderConfig(
        id=f"{request.kind}-preview",
        kind=request.kind,
        name=(request.name or defaults["name"]).strip(),
        base_url=(request.base_url or defaults["base_url"]).strip().rstrip("/"),
        api_key=request.api_key or None,
    )
    if request.kind != "local" and not provider.api_key:
        raise HTTPException(status_code=400, detail="API key is required.")
    return provider, await _discover_provider_models(provider)


async def _fetch_fireworks_catalog(
    client: httpx.AsyncClient,
    provider: LLMProviderConfig,
) -> list[dict]:
    rows: list[dict] = []
    page_token: Optional[str] = None
    for _ in range(20):
        params = {"pageSize": 200}
        if page_token:
            params["pageToken"] = page_token
        response = await client.get(
            FIREWORKS_CATALOG_URL,
            headers=_provider_headers(provider),
            params=params,
            timeout=10.0,
        )
        if response.status_code >= 400:
            raise _catalog_error(response, models_endpoint=True)
        try:
            payload = response.json()
        except ValueError as exc:
            raise CatalogUnavailable(
                status_code=400,
                detail="The models endpoint returned invalid JSON.",
            ) from exc
        page_rows = payload.get("models", []) if isinstance(payload, dict) else []
        rows.extend(row for row in page_rows if isinstance(row, dict))
        page_token = payload.get("nextPageToken") if isinstance(payload, dict) else None
        if not page_token:
            return rows
    raise CatalogUnavailable(status_code=400, detail="The Fireworks model catalog did not finish loading.")


async def _discover_provider_models(
    provider: LLMProviderConfig, *, timeout: float = 10.0,
) -> list[dict]:
    if is_program_kind(provider.kind):
        # The plan's own program lists its models; see ai_connections.
        raise HTTPException(status_code=400, detail="This plan's models come from its own sign-in.")
    if provider.kind in OAUTH_MODEL_PROVIDERS:
        # Account-scoped catalog behind an OAuth session, not a bearer key on
        # a public /models route.
        import chatgpt_auth

        try:
            access_token = await chatgpt_auth.get_access_token()
            return await chatgpt_auth.fetch_models(access_token)
        except chatgpt_auth.ChatGPTAuthError as exc:
            raise HTTPException(status_code=400, detail=exc.message) from exc
    try:
        async with httpx.AsyncClient() as client:
            if provider.kind == "fireworks":
                rows = await _fetch_fireworks_catalog(client, provider)
                response = None
            else:
                response = None
            if provider.kind == "openrouter":
                # OpenRouter's models catalog is public and therefore cannot
                # validate a bearer token. Its key endpoint is authenticated.
                key_response = await client.get(
                    f"{provider.base_url.rstrip('/')}/key",
                    headers=_provider_headers(provider),
                    timeout=timeout,
                )
                if key_response.status_code >= 400:
                    raise _catalog_error(key_response)
            if provider.kind != "fireworks":
                response = await client.get(
                    f"{provider.base_url.rstrip('/')}/models",
                    headers=_provider_headers(provider),
                    timeout=timeout,
                )
    except httpx.RequestError as exc:
        raise CatalogUnavailable(status_code=400, detail=f"Could not reach {provider.name}.") from exc
    if response is not None and response.status_code >= 400:
        raise _catalog_error(response, models_endpoint=True)
    if response is not None:
        try:
            payload = response.json()
        except ValueError as exc:
            raise CatalogUnavailable(status_code=400, detail="The models endpoint returned invalid JSON.") from exc
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            rows = payload.get("data") or payload.get("models") or []
        else:
            rows = []

    normalized_rows: list[dict] = []
    for raw_row in rows:
        if not isinstance(raw_row, dict):
            continue
        row = dict(raw_row)
        model_id = str(row.get("id") or row.get("name") or "")
        if provider.kind == "google" and model_id.startswith("models/"):
            model_id = model_id.removeprefix("models/")
        if not model_id:
            continue
        row["id"] = model_id
        row["name"] = str(
            row.get("display_name")
            or row.get("displayName")
            or row.get("name")
            or model_id
        )
        if provider.kind == "fireworks" and row.get("contextLength"):
            row["context_length"] = row["contextLength"]
        normalized_rows.append(row)
    _remember_discovery(provider, normalized_rows)
    return normalized_rows


async def _profile_provider_model(
    provider: LLMProviderConfig,
    model: LLMProviderModelConfig,
) -> dict:
    from routes.settings import LLMScenarioResult, _profile_endpoint

    config = LLMEndpointConfig(
        url=provider.base_url,
        model=model.model_id,
        api_key=provider.api_key,
        # A full remote context probe can consume tens of thousands of paid
        # tokens. Authenticated remote catalogs supply context while behavioral
        # probes stay deliberately small.
        max_context_tokens=(
            min(model.max_context_tokens, 8192)
            if provider.kind in {"openrouter", "together", "fireworks"}
            else model.max_context_tokens
        ),
        content_policy_enabled=False,
    )
    scenarios, detected = await _profile_endpoint(config)
    if provider.kind in {"openrouter", "together", "fireworks"}:
        scenarios["context"] = LLMScenarioResult(
            passed=True,
            detail=f"Provider reports {model.max_context_tokens:,} tokens",
        )
    _apply_local_profile(model, scenarios, detected, provider.kind)
    if provider.kind in {"local", "together", "fireworks"} and model.reasoning.mode == "none":
        scenarios["thinking"] = LLMScenarioResult(
            passed=False,
            error="Reasoning is required.",
        )
    results = {name: result.model_dump() for name, result in scenarios.items()}
    model.last_test_results = results
    model.last_tested_at = datetime.now(timezone.utc).isoformat()
    failed = [
        scenario for scenario in REQUIRED_MODEL_PROFILE_SCENARIOS
        if not scenarios.get(scenario) or not scenarios[scenario].passed
    ]
    model.last_test_passed = not failed
    required_errors = {
        "vision": "Vision is required.",
        "tools": "Tools are required.",
        "thinking": "Reasoning is required.",
    }
    first_failure = scenarios.get(failed[0]) if failed else None
    model.last_error = None if not failed else required_errors.get(failed[0]) or (
        first_failure.error
        if first_failure and first_failure.error
        else f"{failed[0].capitalize()} test failed."
    )
    return results


async def _test_local_provider_model(
    provider: LLMProviderConfig,
    model: LLMProviderModelConfig,
) -> dict:
    results = await _profile_provider_model(provider, model)
    if not model.last_test_passed:
        raise HTTPException(status_code=400, detail=model.last_error)
    return results


# How often the pickers ask each connected plan for its model list again.
PLAN_REFRESH_SECONDS = 15 * 60
_chatgpt_catalog_refreshed: dict[str, float] = {}


def _due(last: dict, key: str) -> bool:
    at = last.get(key)
    return at is None or time.monotonic() - at >= PLAN_REFRESH_SECONDS


async def _refresh_stale_chatgpt_catalog():
    """Refresh the saved plan model list against the signed-in account every so often.

    The account's list is authoritative and gains new versions over time;
    newest-per-series selection then carries settings over to them.
    """
    import chatgpt_auth
    from ai_connections import model_series
    from ai_connections.chatgpt import remember_live_list, sync_model_settings

    model_series.refresh_soon()
    for provider in _active_providers():
        if provider.kind != "chatgpt" or not provider.enabled:
            continue
        if not _due(_chatgpt_catalog_refreshed, provider.id):
            continue
        if not chatgpt_auth.is_signed_in():
            continue
        try:
            entries = await chatgpt_auth.fetch_models(await chatgpt_auth.get_access_token())
            # The saved list stays the one the pickers show, even when they don't change.
            remember_live_list(entries)
            wanted = [entry["id"] for entry in chatgpt_auth.newest_per_series(entries)]
            if wanted != [model.model_id for model in provider.models]:
                await sync_model_settings(entries)
            _chatgpt_catalog_refreshed[provider.id] = time.monotonic()
        except Exception as exc:
            log.warning("Could not refresh saved ChatGPT model catalog", error=str(exc))


_program_plans_refreshed: dict[str, float] = {}
_program_plan_refreshes: set[asyncio.Task] = set()


def _refresh_program_plans() -> None:
    """Every so often, bring each connected program plan's models up to date, in the background."""
    from ai_connections import get_provider, model_series, programs
    from ai_connections.picker import PROGRAM_KINDS

    model_series.refresh_soon()
    for kind in PROGRAM_KINDS:
        if not _due(_program_plans_refreshed, kind) or not programs.is_enabled(kind):
            continue
        _program_plans_refreshed[kind] = time.monotonic()
        try:
            task = asyncio.get_running_loop().create_task(get_provider(kind).refresh_picker())
        except Exception as exc:
            log.warning("Could not refresh plan models", kind=kind, error=str(exc))
            continue
        _program_plan_refreshes.add(task)
        task.add_done_callback(_program_plan_refreshes.discard)


@router.get("/providers")
async def list_llm_providers():
    await _refresh_stale_chatgpt_catalog()
    return {"providers": [_provider_response(provider) for provider in _active_providers()]}


# A probe asks each server briefly; a slow or offline one is skipped.
PROBE_TIMEOUT_SECONDS = 3.0


async def _probe_served_models(provider: LLMProviderConfig) -> Optional[tuple[str, str, set[str]]]:
    try:
        rows = await _discover_provider_models(provider, timeout=PROBE_TIMEOUT_SECONDS)
    except HTTPException:
        return None
    except Exception as exc:  # a probe never fails the caller
        log.warning("Model probe failed", provider=provider.id, error=str(exc))
        return None
    return provider.id, provider.base_url, {str(row.get("id") or row.get("name")) for row in rows}


@router.post("/providers/probe")
async def probe_llm_providers():
    """Ask each local server which models it serves now.

    Updates the saved models' served flags and saves only when one changed.
    A server that cannot be reached changes nothing; whether the connection
    works is Check connection's business.
    """
    targets = [
        provider for provider in _active_providers()
        if provider.kind == "local" and provider.enabled
    ]
    results = await asyncio.gather(*(_probe_served_models(p) for p in targets))
    # Re-read after the awaits: another request may have saved meanwhile.
    providers = list(get_settings().llm_providers)
    by_id = {provider.id: provider for provider in providers if not provider.deleted_at}
    changed = False
    for result in results:
        if result is None:
            continue
        provider_id, base_url, advertised = result
        provider = by_id.get(provider_id)
        if provider is None or provider.base_url != base_url:
            continue
        before = [model.served for model in provider.models]
        _mark_served_models(provider, advertised)
        if [model.served for model in provider.models] != before:
            changed = True
    if changed:
        _save_providers(providers)
    return {"providers": [_provider_response(provider) for provider in _active_providers()]}


@router.post("/providers/discover")
async def preview_llm_provider_models(request: ProviderCreateRequest):
    provider, rows = await _preview_provider(request)
    rows = _selectable_provider_rows(provider, rows)
    return {
        "provider_name": provider.name,
        "models": [
            {
                "id": str(row.get("id") or row.get("name")),
                "name": str(row.get("name") or row.get("id")),
                "context_length": row.get("context_length"),
            }
            for row in rows
        ],
    }


async def _discover_for_key_save(provider: LLMProviderConfig) -> Optional[list[dict]]:
    """The live model list, or None when a service with a starter set can't list it right now.

    A rejected key still fails the save.
    """
    try:
        return await _discover_provider_models(provider)
    except CatalogUnavailable as exc:
        if provider.kind not in STARTER_MODELS:
            raise
        log.warning(
            "Model list unavailable; switching on starter models without it",
            provider=provider.id, error=str(exc.detail),
        )
        return None


def _add_starter_models(
    provider: LLMProviderConfig, listed: Optional[dict[str, dict]],
) -> list[LLMProviderModelConfig]:
    """Switch on the starter models this key hasn't had yet; return the ones added.

    ``listed`` is the live model list by ID; a starter it lacks is skipped (and
    offered again on a later save). None means the list couldn't be fetched, so
    every starter goes on.
    """
    offered = set(provider.starters_offered)
    present = {model.model_id for model in provider.models}
    added = []
    for model in starter_models(provider.kind, provider.id):
        if model.model_id in present:
            offered.add(model.model_id)
            continue
        if model.model_id in offered:
            continue
        if listed is not None:
            row = listed.get(model.model_id)
            if row is None:
                continue
            if row.get("context_length"):
                model.max_context_tokens = int(row["context_length"])
        provider.models.append(model)
        offered.add(model.model_id)
        added.append(model)
    provider.starters_offered = sorted(offered)
    return added


def _starter_role_picks(provider: LLMProviderConfig) -> tuple[Optional[str], Optional[str]]:
    """The Agent and Fast models to fill empty roles with: the first usable one listed for each."""
    usable = {model.model_id: model.id for model in provider.models if provider.model_available(model)}
    agent = starter_role_model(provider.kind, "agent", usable)
    fast = starter_role_model(provider.kind, "fast", usable)
    return (usable[agent] if agent else None), (usable[fast] if fast else None)


async def _fill_starter_roles(
    provider: LLMProviderConfig, missing: list[str],
) -> None:
    agent, fast = _starter_role_picks(provider)
    missing = [
        role for role in missing
        if (role == "agent" and agent) or (role == "fast" and fast)
    ]
    if not missing:
        return
    try:
        await fill_roles(agent=agent, fast=fast, missing=missing)
    except Exception as exc:
        log.warning("Could not fill model roles", error=str(exc))


@router.post("/providers")
async def create_llm_provider(request: ProviderCreateRequest):
    if request.kind not in PROVIDER_DEFAULTS:
        raise HTTPException(status_code=400, detail="Unsupported provider type.")
    if request.kind in OAUTH_MODEL_PROVIDERS:
        # There is no key to supply — this connection is created by signing
        # in under /api/ai/connections.
        raise HTTPException(
            status_code=400,
            detail="ChatGPT connects by signing in, not with an API key.",
        )
    defaults = PROVIDER_DEFAULTS[request.kind]
    provider_id = f"{request.kind}-{uuid4().hex[:10]}"
    provider = LLMProviderConfig(
        id=provider_id,
        kind=request.kind,
        name=(request.name or defaults["name"]).strip(),
        base_url=(request.base_url or defaults["base_url"]).strip().rstrip("/"),
        api_key=request.api_key or None,
    )
    if request.kind == "local" and not request.name:
        provider.name = urlparse(provider.base_url).netloc or "Local endpoint"
    if request.kind != "local" and not provider.api_key:
        raise HTTPException(status_code=400, detail="API key is required.")

    discovered = await _discover_for_key_save(provider)
    listed = discovered is not None
    discovered = discovered or []
    raw_discovered_by_id = {
        str(row.get("id") or row.get("name")): row for row in discovered
    }
    discovered = _selectable_provider_rows(provider, discovered)
    discovered_by_id = {str(row.get("id") or row.get("name")): row for row in discovered}
    if request.kind in FIXED_MODEL_PROVIDERS:
        provider.models = branded_models(request.kind, provider.id)
        missing = [model.model_id for model in provider.models if model.model_id not in discovered_by_id]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"Provider does not offer: {', '.join(missing)}.",
            )
    else:
        selected = request.model_ids if request.model_ids is not None else (
            [next(iter(discovered_by_id))] if len(discovered_by_id) == 1 else []
        )
        incompatible = [
            model_id for model_id in selected
            if model_id in raw_discovered_by_id and model_id not in discovered_by_id
        ]
        if incompatible:
            _require_provider_capabilities(
                provider, raw_discovered_by_id[incompatible[0]]
            )
        unknown = [model_id for model_id in selected if model_id not in discovered_by_id]
        if unknown:
            raise HTTPException(status_code=400, detail=f"Model not found: {unknown[0]}.")
        provider.models = [
            discovered_model(
                provider.id,
                model_id,
                name=str(discovered_by_id[model_id].get("name") or model_id),
            )
            for model_id in selected
        ]
        for model in provider.models:
            advertised_context = discovered_by_id[model.model_id].get("context_length")
            if advertised_context:
                model.max_context_tokens = int(advertised_context)
        if request.kind in PROFILED_MODEL_PROVIDERS:
            for model in provider.models:
                await _test_local_provider_model(provider, model)
                if request.kind == "openrouter":
                    _apply_openrouter_reasoning_metadata(
                        model, discovered_by_id[model.model_id]
                    )
    starters = _add_starter_models(provider, raw_discovered_by_id if listed else None)
    provider.last_tested_at = datetime.now(timezone.utc).isoformat()
    # An unlisted save hasn't checked the key: leave it unconfirmed.
    provider.last_test_passed = True if listed else None
    if provider.kind != "local" and listed:
        provider.credentials_validated_at = provider.last_tested_at
    missing = await roles_without_model() if starters else []
    providers = list(get_settings().llm_providers)
    providers.append(provider)
    _save_providers(providers)
    if missing:
        await _fill_starter_roles(provider, missing)
    return _provider_response(provider)


def _find_provider(provider_id: str) -> tuple[list[LLMProviderConfig], LLMProviderConfig]:
    providers = list(get_settings().llm_providers)
    for provider in providers:
        if provider.id == provider_id and not provider.deleted_at:
            return providers, provider
    raise HTTPException(status_code=404, detail="Provider not found.")


@router.get("/providers/{provider_id}/models")
async def discover_llm_provider_models(provider_id: str):
    _, provider = _find_provider(provider_id)
    if provider.kind in OAUTH_MODEL_PROVIDERS:
        # Its catalog is account-scoped and comes from the signed-in session.
        raise HTTPException(
            status_code=400,
            detail="This connection's models come from your ChatGPT account.",
        )
    rows = await _discover_provider_models(provider)
    rows = _selectable_provider_rows(provider, rows)
    selected = {model.model_id for model in provider.models if model.enabled}
    return {
        "models": [
            {
                "id": str(row.get("id") or row.get("name")),
                "name": str(row.get("name") or row.get("id")),
                "selected": str(row.get("id") or row.get("name")) in selected,
                "context_length": row.get("context_length"),
            }
            for row in rows
        ]
    }


@router.post("/providers/{provider_id}/models/profile")
async def profile_llm_provider_model(
    provider_id: str,
    request: ProviderModelProfileRequest,
):
    """Profile one selectable model without adding it to the provider."""
    _, provider = _find_provider(provider_id)
    if provider.kind not in PROFILED_MODEL_PROVIDERS:
        raise HTTPException(status_code=400, detail="This provider has fixed model capabilities.")

    rows = await _discover_provider_models(provider)
    by_id = {str(row.get("id") or row.get("name")): row for row in rows}
    advertised = by_id.get(request.model_id)
    if not advertised:
        raise HTTPException(status_code=400, detail="Model is no longer available from this provider.")
    _require_provider_capabilities(provider, advertised)

    existing = next(
        (model for model in provider.models if model.model_id == request.model_id),
        None,
    )
    model = existing.model_copy(deep=True) if existing else discovered_model(
        provider.id,
        request.model_id,
        name=request.name or str(advertised.get("name") or request.model_id),
    )
    model.served = True
    advertised_context = advertised.get("context_length")
    if request.max_context_tokens:
        model.max_context_tokens = request.max_context_tokens
    elif advertised_context:
        model.max_context_tokens = int(advertised_context)

    await _profile_provider_model(provider, model)
    if provider.kind == "openrouter":
        _apply_openrouter_reasoning_metadata(model, advertised)
    return {"model": model.model_dump()}


@router.patch("/providers/{provider_id}")
async def update_llm_provider(provider_id: str, request: ProviderUpdateRequest):
    providers, saved = _find_provider(provider_id)
    # Edit a copy: nothing in memory changes unless the whole update is saved,
    # so a request that fails part way can be retried as it was sent.
    provider = saved.model_copy(deep=True)
    providers[providers.index(saved)] = provider
    replaces = _validated_replaces(provider, request)
    updates = request.model_dump(exclude_unset=True)
    if "api_key" in updates and str(updates["api_key"] or "").startswith("***"):
        updates.pop("api_key")
    if provider.kind in OAUTH_MODEL_PROVIDERS:
        if "base_url" in updates and str(updates["base_url"] or "").rstrip("/") != provider.base_url:
            raise HTTPException(
                status_code=400,
                detail="ChatGPT's address can't be changed.",
            )
        updates.pop("base_url", None)
    candidate = provider.model_copy(deep=True)
    for field in ("name", "base_url", "api_key", "enabled"):
        if field in updates:
            setattr(candidate, field, updates[field])
    connection_checked = any(field in updates for field in ("base_url", "api_key"))
    # Saving a key switches on the starter models it hasn't had yet.
    key_saved = (
        "api_key" in updates and provider.kind in STARTER_MODELS
        and request.models is None and request.model_ids is None
    )
    listed = True
    advertised_by_id: dict[str, dict] = {}
    if connection_checked:
        discovered = await _discover_for_key_save(candidate) if key_saved else (
            await _discover_provider_models(candidate)
        )
        listed = discovered is not None
        advertised_by_id = {
            str(row.get("id") or row.get("name")): row for row in discovered or []
        }
        # Pointing a provider at another server may leave saved models behind;
        # the save goes through and those models read as not served.
        if listed:
            _mark_served_models(candidate, set(advertised_by_id))
        if listed and candidate.kind in {"openrouter", "together", "fireworks"}:
            for model in candidate.models:
                if model.enabled and model.served:
                    _require_provider_capabilities(
                        candidate, advertised_by_id[model.model_id]
                    )
    for field in ("name", "base_url", "api_key", "enabled"):
        if field in updates:
            setattr(provider, field, getattr(candidate, field))
    if connection_checked:
        for model, checked in zip(provider.models, candidate.models):
            model.served = checked.served
        provider.last_tested_at = datetime.now(timezone.utc).isoformat()
        provider.last_test_passed = True if listed else None
        provider.last_error = None
        if provider.kind != "local":
            provider.credentials_validated_at = provider.last_tested_at if listed else None
    starters = (
        _add_starter_models(provider, advertised_by_id if listed else None)
        if key_saved else []
    )
    if request.models is not None:
        was_on = {model.id for model in saved.models if saved.model_available(model)}
        provider.models = _validated_models(provider, request.models)
    elif request.model_ids is not None:
        rows = await _discover_provider_models(provider)
        by_id = {str(row.get("id") or row.get("name")): row for row in rows}
        unknown = [model_id for model_id in request.model_ids if model_id not in by_id]
        if unknown:
            raise HTTPException(status_code=400, detail=f"Model not found: {unknown[0]}.")
        if provider.kind in {"openrouter", "together", "fireworks"}:
            for model_id in request.model_ids:
                _require_provider_capabilities(provider, by_id[model_id])
        existing = {model.model_id: model for model in provider.models}
        provider.models = [
            existing.get(model_id) or discovered_model(
                provider.id, model_id, name=str(by_id[model_id].get("name") or model_id)
            )
            for model_id in request.model_ids
        ]
        _mark_served_models(provider, set(by_id))
    cached = _served_cache.get(provider.id)
    if cached and cached[0] != provider.base_url:
        # Another server: what the old one advertised says nothing about it.
        _forget_discovery(provider.id)
    if replaces:
        levels = {model.id: list(model.reasoning.levels) for model in provider.models}
        # Databases first: until the provider is saved, the old model is still
        # in its list, so a failed repoint can be retried with the same request.
        try:
            await repoint_profile_databases(replaces, levels)
            repoint_config_selections(replaces, levels)
        except Exception as exc:
            log.warning("Could not repoint model choices", replaces=replaces, error=str(exc))
            raise HTTPException(
                status_code=503, detail="Could not update saved model choices. Try again.",
            ) from exc
    turned_on = None
    # A replacement carries the old model's role choices over instead. Models
    # turned on one at a time after a check (local servers, and API-key
    # services with open catalogs) fill roles that have no working model.
    if provider.kind in PROFILED_MODEL_PROVIDERS and request.models is not None and not replaces:
        turned_on = next((
            model for model in provider.models
            if model.id not in was_on and provider.model_available(model) and model.last_test_passed
        ), None)
    # Roles with no working model, judged before this model counts.
    missing = await roles_without_model() if turned_on is not None or starters else []
    _save_providers(providers, replaces)
    if missing and starters:
        await _fill_starter_roles(provider, missing)
    elif missing:
        try:
            await fill_roles(agent=turned_on.id, fast=turned_on.id, missing=missing)
        except Exception as exc:
            log.warning("Could not fill model roles", error=str(exc))
    return _provider_response(provider)


def _validated_replaces(provider: LLMProviderConfig, request: ProviderUpdateRequest) -> dict[str, str]:
    if not request.replaces:
        return {}
    if request.models is None:
        raise HTTPException(status_code=400, detail="A replacement needs the new model list.")
    saved = {model.id for model in provider.models}
    incoming = {str(row.get("id") or "") for row in request.models if isinstance(row, dict)}
    for old_slug, new_slug in request.replaces.items():
        if old_slug not in saved:
            raise HTTPException(status_code=400, detail=f"Model not found: {old_slug}.")
        if old_slug in incoming:
            raise HTTPException(status_code=400, detail=f"{old_slug} is still in the model list.")
        if new_slug not in incoming:
            raise HTTPException(status_code=400, detail=f"{new_slug} is not in the model list.")
    return dict(request.replaces)


@router.post("/providers/{provider_id}/test")
async def test_llm_provider(provider_id: str):
    providers, provider = _find_provider(provider_id)
    try:
        rows = await _discover_provider_models(provider)
        advertised_by_id = {str(row.get("id") or row.get("name")): row for row in rows}
        missing = _mark_served_models(provider, set(advertised_by_id))
        if provider.kind in {"openrouter", "together", "fireworks"}:
            for model in provider.models:
                if model.enabled and model.served:
                    _require_provider_capabilities(
                        provider, advertised_by_id[model.model_id]
                    )
        model_checks = {}
        if provider.kind == "local":
            for model in provider.models:
                if not model.enabled or not model.served:
                    continue
                model_checks[model.model_id] = await _test_local_provider_model(provider, model)
        provider.last_test_passed = True
        provider.last_error = None
    except HTTPException as exc:
        provider.last_test_passed = False
        provider.last_error = str(exc.detail)
        provider.last_tested_at = datetime.now(timezone.utc).isoformat()
        _save_providers(providers)
        raise
    provider.last_tested_at = datetime.now(timezone.utc).isoformat()
    if provider.kind != "local":
        provider.credentials_validated_at = provider.last_tested_at
    _save_providers(providers)
    return {
        "status": "ready",
        "model_count": len(rows),
        "tested_at": provider.last_tested_at,
        "model_checks": model_checks,
        # The connection works; these saved models are no longer served.
        "missing_models": missing,
        "detail": _missing_models_detail(missing) if missing else None,
    }


@router.delete("/providers/{provider_id}")
async def delete_llm_provider(provider_id: str):
    providers, provider = _find_provider(provider_id)
    provider.deleted_at = datetime.now(timezone.utc).isoformat()
    provider.enabled = False
    _forget_discovery(provider.id)
    _save_providers(providers)
    return {"status": "deleted"}


def _fallback_provider_model_entry(models: list[dict], lockdown: bool) -> Optional[dict]:
    """First available provider model — the resolver's last-resort fallback."""
    return next(
        (
            m for m in models
            if m.get("source") == "provider" and m.get("available")
            and (not lockdown or m.get("provider_kind") == "local")
        ),
        None,
    )


@router.get("/available")
async def get_available_models(project_id: Optional[int] = Query(None)):
    """Get available models for the chat model picker.

    Merges Stimma Cloud catalog with locally configured endpoints.
    Optionally includes project-level default when project_id is provided.
    """
    await _refresh_stale_chatgpt_catalog()
    _refresh_program_plans()
    models = []
    settings = get_settings()
    lockdown = is_privacy_lockdown_enabled()
    cloud_status = "privacy_lockdown" if lockdown else "not_logged_in"
    cloud_message = "" if lockdown else "Sign in to your Stimma account to use hosted models."
    cloud_entries = []
    cloud_authenticated = False
    # Stimma Cloud chat models are listed only for profiles that kept them,
    # and tagged Legacy there.
    import llm_resolver
    cloud_chat = llm_resolver.cloud_chat_enabled()

    # 1. Fetch cloud catalog if authenticated
    try:
        from firebase_auth import get_valid_id_token
        id_token = None if lockdown else await get_valid_id_token()
        cloud_authenticated = bool(id_token)
        if id_token:
            cloud_status = "cloud_unreachable"
            cloud_message = "Stimma cannot be reached."
            base_url = settings.cloud.base_url
            url = f"{base_url}/api/llm/v1/models"
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    url,
                    headers=with_cloud_access_headers({"Authorization": f"Bearer {id_token}"}),
                    timeout=10.0,
                )
                if response.status_code == 200:
                    data = response.json()
                    cloud_entries = data.get('data', [])
                    cloud_status = "available"
                    cloud_message = ""
                    # Update resolver cache
                    set_catalog_cache(cloud_entries)
                    for entry in cloud_entries if cloud_chat else []:
                        models.append({
                            "slug": entry["slug"],
                            "source": "stimma_cloud",
                            "name": entry["name"],
                            "description": entry.get("description", ""),
                            "based_on": entry.get("based_on"),
                            "available": True,
                            "status": "available",
                            "max_context_tokens": get_max_context_tokens(entry["slug"]),
                            "provider_id": "stimma",
                            "provider_name": entry.get("provider_name", "Stimma"),
                            "model_vendor": entry.get("model_vendor"),
                            "upstream_provider": entry.get("upstream_provider"),
                            "canonical_model_id": entry.get("canonical_model_id"),
                            "reasoning": entry.get("reasoning"),
                            "cost_tier": entry.get("cost_tier"),
                            "supports_tools": entry.get("supports_tools", True),
                            "input_modalities": entry.get("input_modalities", ["text"]),
                            "is_default": entry.get("is_default", False),
                            "legacy": True,
                        })
                elif response.status_code in (401, 403):
                    cloud_status = "subscription_required"
                    cloud_message = "Your Stimma account does not currently include hosted models."
    except Exception as e:
        log.warning("failed to fetch cloud model catalog", error=str(e))

    # The fallback names are compiled into the app; they do not come from a
    # network request. Even so, Cloud models should be absent—not advertised as
    # unavailable—while Privacy Lockdown is active.
    if cloud_authenticated and cloud_chat and not cloud_entries and not lockdown:
        for slug in PUBLIC_CLOUD_FALLBACK_MODELS:
            models.append({
                "slug": slug,
                "source": "stimma_cloud",
                "name": PUBLIC_CLOUD_FALLBACK_MODELS[slug],
                "description": cloud_message,
                "available": False,
                "status": cloud_status,
                "max_context_tokens": get_max_context_tokens(slug),
                "legacy": True,
            })

    # 2. Add user-owned providers. Provider-qualified model IDs avoid actual
    # collisions; canonical IDs let the picker lead with one route per model.
    from ai_connections.picker import saved_models as saved_plan_models
    for provider in _active_providers():
        if not provider.enabled:
            continue
        provider_name = _provider_display_name(provider)
        plan_meta_by_id = (
            {m.id: m for m in saved_plan_models(provider.kind, provider)}
            if provider.kind in ("claude", "chatgpt", "antigravity")
            else {}
        )
        for provider_model in provider.models:
            if not provider_model.enabled:
                continue
            canonical_id = canonical_model_id(provider.kind, provider_model.model_id)
            plan_meta = plan_meta_by_id.get(provider_model.model_id)
            models.append({
                "slug": provider_model.id,
                "source": "provider",
                "provider_id": provider.id,
                "provider_name": provider_name,
                "provider_kind": provider.kind,
                "model_vendor": provider_model.model_vendor,
                "canonical_model_id": canonical_id,
                "name": provider_model.name,
                "description": f"via {provider_name}",
                "available": provider.model_available(provider_model),
                "status": (
                    "provider_unavailable" if provider.last_test_passed is False
                    else "not_served" if not provider_model.served
                    else "available"
                ),
                "max_context_tokens": min(256_000, provider_model.max_context_tokens),
                "reasoning": provider_model.reasoning.model_dump(),
                "supports_tools": provider_model.supports_tools,
                "input_modalities": provider_model.input_modalities,
                **({"series": plan_meta.series} if plan_meta and plan_meta.series else {}),
                **({"default_for": list(plan_meta.default_for)} if plan_meta and plan_meta.default_for else {}),
            })
    preferred = shadowed_routes(
        (model["slug"], model.get("canonical_model_id"), model.get("provider_kind", STIMMA_ROUTE))
        for model in models
        if model["available"]
    )
    models_by_slug = {model["slug"]: model for model in models}
    for model in models:
        preferred_slug = preferred.get(model["slug"])
        if preferred_slug:
            model["collapsed"] = True
            model["preferred_slug"] = preferred_slug
            model["shadowed_by_provider"] = models_by_slug[preferred_slug]["provider_name"]

    # 3. Keep the legacy endpoint pair available until it is migrated into a
    # provider. New local servers are represented independently above.
    agent_config = settings.llms.get('agent')
    agent_fast_config = settings.llms.get('agent-fast')
    agent_has_endpoint = (
        agent_config and agent_config.endpoint and agent_config.endpoint.url
    )
    agent_fast_has_endpoint = (
        agent_fast_config and agent_fast_config.endpoint and agent_fast_config.endpoint.url
    )

    if agent_has_endpoint and agent_fast_has_endpoint:
        # Both endpoints configured — offer as a selectable pair
        agent_model = agent_config.endpoint.model or "custom"
        local_max_context_tokens = agent_config.endpoint.max_context_tokens
        models.append({
            "slug": "local",
            "source": "endpoint",
            "name": agent_model,
            # Kept for tooltips and non-picker consumers; the picker renders
            # endpoint_url/endpoint_model as separate truncated lines.
            "description": f"{agent_config.endpoint.url} ({agent_model})",
            "endpoint_url": agent_config.endpoint.url,
            "endpoint_model": agent_model,
            "available": True,
            "status": "available",
            "max_context_tokens": local_max_context_tokens,
            "supports_tools": agent_config.endpoint.supports_tools,
            "input_modalities": agent_config.endpoint.input_modalities,
        })
    else:
        local_max_context_tokens = 128_000
        models.append({
            "slug": "local",
            "source": "endpoint",
            "name": "Local model endpoint",
            "description": "Connect AI in Settings > AI connections.",
            "available": False,
            "status": "local_missing",
            "max_context_tokens": local_max_context_tokens,
        })

    auto_model = {
        "slug": "auto",
        "source": "auto",
        "name": "Set up a local model" if lockdown else "Set up AI models",
        "description": (
            "Connect AI in Settings > AI connections."
            if lockdown
            # Signing in brings chat models only where Stimma Cloud chat is kept.
            else "Add a model provider or sign in to your Stimma account."
            if cloud_chat
            else "Connect your AI in Settings > AI connections."
        ),
        "available": False,
        "status": "llm_not_configured",
        "resolved_slug": None,
        "max_context_tokens": get_max_context_tokens('stimma:minimax-m3'),
    }
    # What `auto` means for a chat has to come from the resolver, not from a
    # hardcoded slug: the picker showing one model while Settings and the
    # actual call use another is worse than showing nothing.
    auto_chat_slug = await resolve_auto_slug("chat")
    auto_chat_entry = next(
        (m for m in models if m.get("slug") == auto_chat_slug and m.get("available")),
        None,
    )
    if auto_chat_entry:
        auto_model.update({
            "name": f"Auto: {auto_chat_entry['name']}",
            "description": auto_chat_entry.get("description", ""),
            "available": True,
            "status": "available",
            "resolved_slug": auto_chat_slug,
            "max_context_tokens": auto_chat_entry.get(
                "max_context_tokens", get_max_context_tokens(auto_chat_slug)
            ),
        })
    elif agent_has_endpoint and agent_fast_has_endpoint:
        auto_model.update({
            "name": f"Auto: {agent_model}",
            "description": "Uses your configured model endpoint.",
            "available": True,
            "status": "available",
            "resolved_slug": "local",
            "max_context_tokens": local_max_context_tokens,
        })
    else:
        # Mirror the resolver's last-resort fallback: with no cloud and no
        # legacy endpoint pair, 'auto' uses the first working provider model
        # so one configured model never needs an explicit selection.
        fallback = _fallback_provider_model_entry(models, lockdown)
        if fallback:
            auto_model.update({
                "name": f"Auto: {fallback['name']}",
                "description": f"Uses {fallback['name']} via {fallback['provider_name']}.",
                "available": True,
                "status": "available",
                "resolved_slug": fallback["slug"],
                "max_context_tokens": fallback["max_context_tokens"],
            })

    # Acceptance lane: the resolver (_acceptance_llm_config) serves a
    # deterministic in-process LLM for every role regardless of cloud auth or
    # local endpoint config, so the picker must advertise `auto` as available.
    # Otherwise the model list loads as "unavailable" and the composer silently
    # no-ops sends — a race the acceptance chat tests only win by sending before
    # /models/available resolves.
    from llm_resolver import acceptance_llm_enabled
    if acceptance_llm_enabled():
        cloud_status = "available"
        cloud_message = ""
        auto_model.update({
            "name": "Auto: Acceptance LLM",
            "description": "Deterministic in-process model used by the acceptance lane.",
            "available": True,
            "status": "available",
            "resolved_slug": "auto",
            "max_context_tokens": get_max_context_tokens('stimma:minimax-m3'),
        })

    models.insert(0, auto_model)

    # Configured vs merely unavailable: "configured" means the user has opted
    # into SOME LLM source — an enabled provider model, a legacy endpoint, or a
    # Stimma account that has ever held credits — even if it is currently
    # broken (failed test, zero balance, cloud unreachable). The client hides
    # or grays optional LLM surfaces only when this is False; a configured-but-
    # broken source keeps the UI intact and fails loudly on use.
    from auth_storage import load_auth_state
    from llm_resolver import account_ever_had_credits
    has_provider_models = any(
        provider.enabled and any(pm.enabled for pm in provider.models)
        for provider in _active_providers()
    )
    cloud_opted_in = (
        cloud_authenticated
        and cloud_chat
        and not lockdown
        and account_ever_had_credits(load_auth_state())
    )
    llm_configured = bool(
        acceptance_llm_enabled()
        or has_provider_models
        or agent_has_endpoint
        or agent_fast_has_endpoint
        or cloud_opted_in
    )

    # 4. Resolve every role: project override -> profile setting -> auto.
    project_overrides: dict[str, Optional[str]] = {role: None for role in SETTINGS_ROLES}
    project_efforts: dict[str, Optional[str]] = {role: None for role in SETTINGS_ROLES}
    if project_id is not None:
        try:
            from core.profile_context import get_current_profile
            from database_registry import get_database_registry

            db = get_database_registry().get_database(get_current_profile())
            async with db.async_session_maker() as session:
                # A project overrides a slot; read it the way every runner does.
                for role in SETTINGS_ROLES:
                    project_overrides[role], project_efforts[role] = await read_project_slot(
                        session, project_id, role)
        except Exception as e:
            log.warning("failed to fetch project model overrides", error=str(e))

    def _lockdown_safe(slug: Optional[str]) -> Optional[str]:
        # A saved cloud slug can't be honored during lockdown; show it as auto,
        # matching what resolve_chat_model_slug will actually do.
        if lockdown and slug not in {None, "auto", "local"}:
            return "auto"
        # Likewise a Cloud chat model once they are turned off.
        if not cloud_chat and slug and slug.startswith("stimma:"):
            return "auto"
        return slug

    def _reasoning_for(slug: Optional[str], catalog: list) -> dict:
        entry = next((m for m in catalog if m.get("slug") == slug), None)
        return (entry or {}).get("reasoning") or {}

    def _block(role: str, slug: Optional[str], pinned_effort: Optional[str]) -> dict:
        """One resolution outcome: the model, the level, and that model's ladder.

        The client renders straight from these, so switching a row (or resetting
        the section) can repaint immediately instead of waiting on a round trip
        and visibly flipping from the old value to the new one.
        """
        reasoning = _reasoning_for(slug, models)
        levels = reasoning.get("levels") or []
        effort = pinned_effort if pinned_effort in levels else seed_effort(
            role, levels, reasoning.get("default"), reasoning.get("quick_task")
        )
        return {"model": slug, "effort": effort, "levels": levels}

    role_defaults = {}
    for role in SETTINGS_ROLES:
        profile_setting = _lockdown_safe(
            normalize_model_slug(settings.get_role_model_slug(role))
        )
        override = normalize_model_slug(project_overrides.get(role))
        # A project choice that can't run now yields to the profile's, as it
        # does when the project's chats and flows run.
        override = None if pinned_slug_falls_through(override) else _lockdown_safe(override)
        is_fast_slot = slot_for_role(role) == "fast"
        profile_effort = None if is_fast_slot else settings.get_role_effort(role)
        project_effort = None if is_fast_slot else project_efforts.get(role)

        resolved_for_role = await resolve_role_model_slug(
            role, project_slug=override,
        ) if override else await resolve_role_model_slug(role)

        role_defaults[role] = {
            "profile": profile_setting or "auto",
            "project": override,
            # In effect right now, given whatever is saved.
            "resolved": _block(role, resolved_for_role, project_effort or profile_effort),
            # What this role falls to with nothing saved at all — what a reset
            # lands on, so the client can show it without asking again.
            "auto": _block(role, await resolve_auto_slug(role), None),
            # What the profile resolves to, ignoring any project override —
            # what a project row inherits.
            "inherited": _block(
                role, await resolve_role_model_slug(role), profile_effort
            ),
        }

    # The two slots, as the settings screens show them: each reads as the role
    # that leads it.
    for slot, roles in PROJECT_SLOT_ROLES.items():
        role_defaults[slot] = role_defaults[roles[0]]

    # The chat role keeps its own top-level keys — the model picker and several
    # older consumers read them by name.
    effective_global_default = role_defaults["chat"]["profile"]
    effective_project_default = role_defaults["chat"]["project"]

    saved_slugs = {
        slug
        for entry in role_defaults.values()
        for slug in (entry["profile"], entry["project"])
        if slug and slug not in {m["slug"] for m in models}
    }
    for slug in saved_slugs:
        models.append({
            "slug": slug,
            "source": "stimma_cloud" if slug != "local" else "endpoint",
            "name": f"Unknown model: {slug}",
            "description": "This saved model is no longer available.",
            "available": False,
            "status": "model_missing",
            "max_context_tokens": get_max_context_tokens(slug),
        })

    if not cloud_chat and not lockdown and not acceptance_llm_enabled():
        # Credits say nothing about chat here; the client must not offer them for it.
        cloud_status = "cloud_chat_off"
        cloud_message = ""

    return {
        "models": models,
        "global_default": effective_global_default,
        "role_defaults": role_defaults,
        "reasoning_levels": getattr(settings, "llm_reasoning_levels", {}),
        "project_default": effective_project_default,
        "cloud_status": cloud_status,
        "cloud_message": cloud_message,
        "llm_configured": llm_configured,
    }


# --- ChatGPT plan (OAuth) ---------------------------------------------------
#
# A second way to reach OpenAI models: signed in with a ChatGPT subscription
# instead of an API key. Kept as its own provider so both can be configured at
# once and the funding source stays visible everywhere a model is chosen.
# Sign-in, status and sign-out live under /api/ai/connections.


async def _sync_chatgpt_provider(access_token: str) -> LLMProviderConfig:
    """Rebuild the ChatGPT provider entry from the account's live model list."""
    import chatgpt_auth
    from ai_connections.chatgpt import sync_model_settings

    try:
        return await sync_model_settings(await chatgpt_auth.fetch_models(access_token))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
