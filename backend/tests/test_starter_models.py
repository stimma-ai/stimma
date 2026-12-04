"""Saving an OpenRouter, Fireworks AI or Together AI key switches on its starter models."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from config import LLMProviderModelConfig
from llm import _apply_endpoint_reasoning
from llm_provider_catalog import STARTER_MODELS, starter_models
from tests.test_ai_connection_picker import World, local_provider, world  # noqa: F401  (fixture)

GONE = "missing-provider:gone"


def catalog_row(kind: str, model_id: str) -> dict:
    """One live /models row that passes the provider's capability filter."""
    if kind == "openrouter":
        return {
            "id": model_id, "name": model_id, "context_length": 500_000,
            "architecture": {"input_modalities": ["text", "image"]},
            "supported_parameters": ["tools", "reasoning"],
            "reasoning": {"mandatory": False},
        }
    if kind == "fireworks":
        return {
            "id": model_id, "name": model_id, "context_length": 500_000,
            "supportsImageInput": True, "supportsTools": True, "supportsServerless": True,
        }
    return {"id": model_id, "name": model_id, "type": "chat", "context_length": 500_000}


def live_list(monkeypatch, kind: str, *, without=(), extra=("vendor/other-model",)):
    """Fake the provider's model list: the starter set minus ``without``, plus ``extra``."""
    import routes.models as models_route

    ids = [row["model_id"] for row in STARTER_MODELS[kind]["models"] if row["model_id"] not in without]
    rows = [catalog_row(kind, model_id) for model_id in [*ids, *extra]]
    calls = []

    async def discover(provider, **_kwargs):
        calls.append(provider.api_key)
        return [dict(row) for row in rows]

    monkeypatch.setattr(models_route, "_discover_provider_models", discover)
    return calls


def list_fails(monkeypatch, error: HTTPException):
    import routes.models as models_route

    async def discover(provider, **_kwargs):
        raise error

    monkeypatch.setattr(models_route, "_discover_provider_models", discover)


async def connect(kind: str):
    import routes.models as models_route

    response = await models_route.create_llm_provider(
        models_route.ProviderCreateRequest(kind=kind, api_key="test-key", model_ids=[]),
    )
    return response["id"]


def saved(world, provider_id):  # noqa: F811
    return next(p for p in world.settings.llm_providers if p.id == provider_id)


def model_ids(provider) -> list[str]:
    return [model.model_id for model in provider.models]


class TestConnecting:
    async def test_switches_on_listed_starters_ready_to_use(self, world, monkeypatch):  # noqa: F811
        world.roles.update({role: GONE for role in world.roles})
        live_list(monkeypatch, "openrouter", without=("minimax/minimax-m4",))
        provider = saved(world, await connect("openrouter"))

        expected = [row["model_id"] for row in STARTER_MODELS["openrouter"]["models"]]
        expected.remove("minimax/minimax-m4")
        assert model_ids(provider) == expected, "a starter the service no longer lists stays off"
        assert "vendor/other-model" not in model_ids(provider)
        for model in provider.models:
            assert model.enabled and model.last_test_passed is True
            assert all(result["passed"] for result in model.last_test_results.values())
            assert model.max_context_tokens == 500_000, "the live context length wins"
        assert provider.last_test_passed is True and provider.credentials_validated_at

    async def test_fills_empty_roles_with_the_defaults(self, world, monkeypatch):  # noqa: F811
        world.roles.update({role: GONE for role in world.roles})
        live_list(monkeypatch, "openrouter")
        provider_id = await connect("openrouter")
        assert world.roles == {
            "chat": f"{provider_id}:z-ai/glm-5.4",
            "flow": f"{provider_id}:z-ai/glm-5.4",
            "quick_task": f"{provider_id}:deepseek/deepseek-v4.1-flash-1017",
            "tool_assistant": f"{provider_id}:deepseek/deepseek-v4.1-flash-1017",
        }

    async def test_missing_default_falls_back_to_the_next_listed_model(self, world, monkeypatch):  # noqa: F811
        world.roles.update({role: GONE for role in world.roles})
        live_list(monkeypatch, "openrouter", without=("z-ai/glm-5.4", "deepseek/deepseek-v4.1-flash-1017"))
        provider_id = await connect("openrouter")
        assert world.roles["chat"] == f"{provider_id}:moonshotai/kimi-k3.1-pro"
        assert world.roles["quick_task"] == f"{provider_id}:qwen/qwen3.8-flash"

    async def test_working_role_choices_are_kept(self, world, monkeypatch):  # noqa: F811
        world.settings.llm_providers.append(local_provider())
        world.roles.update({"chat": "local-box:qwen", "flow": GONE, "quick_task": GONE, "tool_assistant": GONE})
        live_list(monkeypatch, "fireworks")
        provider_id = await connect("fireworks")
        assert world.roles["chat"] == "local-box:qwen"
        assert world.roles["flow"] == f"{provider_id}:accounts/fireworks/models/kimi-k3p1-pro"
        assert world.roles["quick_task"] == f"{provider_id}:accounts/fireworks/models/deepseek-v4p1-flash-1017"

    async def test_together_starters(self, world, monkeypatch):  # noqa: F811
        world.roles.update({role: GONE for role in world.roles})
        live_list(monkeypatch, "together")
        provider = saved(world, await connect("together"))
        assert model_ids(provider) == [row["model_id"] for row in STARTER_MODELS["together"]["models"]]
        assert world.roles["chat"] == f"{provider.id}:moonshotai/Kimi-K3.1-Pro"
        assert world.roles["quick_task"] == f"{provider.id}:deepseek-ai/DeepSeek-V4.1-Flash-1017"


class TestListUnavailable:
    async def test_starters_go_on_without_the_list(self, world, monkeypatch):  # noqa: F811
        import routes.models as models_route

        world.roles.update({role: GONE for role in world.roles})
        list_fails(monkeypatch, models_route.CatalogUnavailable(status_code=400, detail="The provider is unavailable."))
        provider = saved(world, await connect("fireworks"))
        assert model_ids(provider) == [row["model_id"] for row in STARTER_MODELS["fireworks"]["models"]]
        assert all(model.enabled for model in provider.models)
        assert provider.last_test_passed is None, "the key was not confirmed"
        assert provider.credentials_validated_at is None
        assert world.roles["chat"] == f"{provider.id}:accounts/fireworks/models/kimi-k3p1-pro"

    async def test_a_rejected_key_still_fails(self, world, monkeypatch):  # noqa: F811
        list_fails(monkeypatch, HTTPException(status_code=400, detail="API key is invalid."))
        with pytest.raises(HTTPException) as caught:
            await connect("openrouter")
        assert caught.value.detail == "API key is invalid."
        assert world.settings.llm_providers == []

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_busy_or_down_service_is_unavailable_not_a_bad_key(self, status):
        import httpx
        import routes.models as models_route

        response = httpx.Response(status, text="error")
        assert isinstance(models_route._catalog_error(response), models_route.CatalogUnavailable)

    @pytest.mark.parametrize("status", [401, 402, 403])
    def test_key_problems_are_not_unavailable(self, status):
        import httpx
        import routes.models as models_route

        response = httpx.Response(status, text="error")
        assert not isinstance(models_route._catalog_error(response), models_route.CatalogUnavailable)


class TestSavingTheKeyAgain:
    async def test_no_duplicates_and_removed_models_stay_removed(self, world, monkeypatch):  # noqa: F811
        import routes.models as models_route

        live_list(monkeypatch, "openrouter", without=("minimax/minimax-m4",))
        provider_id = await connect("openrouter")
        provider = saved(world, provider_id)
        # The user removes one starter and switches another off.
        provider.models = [m for m in provider.models if m.model_id != "qwen/qwen3.8-flash"]
        next(m for m in provider.models if m.model_id == "z-ai/glm-5.3-flash").enabled = False

        live_list(monkeypatch, "openrouter")
        await models_route.update_llm_provider(provider_id, models_route.ProviderUpdateRequest(api_key="new-key"))
        provider = saved(world, provider_id)
        ids = model_ids(provider)
        assert len(ids) == len(set(ids))
        assert "qwen/qwen3.8-flash" not in ids, "a removed starter is not brought back"
        assert not next(m for m in provider.models if m.model_id == "z-ai/glm-5.3-flash").enabled
        assert "minimax/minimax-m4" in ids, "a starter listed again is switched on"

    async def test_existing_role_choices_are_kept(self, world, monkeypatch):  # noqa: F811
        import routes.models as models_route

        world.roles.update({role: GONE for role in world.roles})
        live_list(monkeypatch, "openrouter", without=("minimax/minimax-m4",))
        provider_id = await connect("openrouter")
        world.roles["chat"] = f"{provider_id}:qwen/qwen3.8-27b"

        live_list(monkeypatch, "openrouter")
        await models_route.update_llm_provider(provider_id, models_route.ProviderUpdateRequest(api_key="new-key"))
        assert world.roles["chat"] == f"{provider_id}:qwen/qwen3.8-27b"

    async def test_list_unavailable_keeps_saved_models_served(self, world, monkeypatch):  # noqa: F811
        import routes.models as models_route

        live_list(monkeypatch, "together")
        provider_id = await connect("together")
        list_fails(monkeypatch, models_route.CatalogUnavailable(status_code=400, detail="Could not reach Together AI."))
        await models_route.update_llm_provider(provider_id, models_route.ProviderUpdateRequest(api_key="new-key"))
        provider = saved(world, provider_id)
        assert all(model.served and model.enabled for model in provider.models)
        assert provider.api_key == "new-key"


class TestManifest:
    @pytest.mark.parametrize("kind", sorted(STARTER_MODELS))
    def test_roles_name_manifest_models_and_fast_models_can_stop_thinking(self, kind):
        starter = STARTER_MODELS[kind]
        listed = {row["model_id"]: row for row in starter["models"]}
        assert starter["agent"] and starter["fast"]
        assert set(starter["agent"]) | set(starter["fast"]) == set(listed)
        for model_id in starter["fast"]:
            reasoning = listed[model_id]["reasoning"]
            assert reasoning.quick_task == "off" == reasoning.levels[0], model_id
        for model in starter_models(kind, f"{kind}-x"):
            assert model.supports_tools and "image" in model.input_modalities
            assert all(level in model.reasoning.wire_levels for level in model.reasoning.levels)

    @pytest.mark.parametrize("kind,model_id,quick,normal", [
        ("openrouter", "deepseek/deepseek-v4.1-flash-1017",
         {"reasoning": {"enabled": False}}, {"reasoning": {"effort": "high"}}),
        ("openrouter", "z-ai/glm-5.4", {"reasoning": {"effort": "low"}}, {"reasoning": {"effort": "max"}}),
        ("fireworks", "accounts/fireworks/models/deepseek-v4p1-flash-1017",
         {"reasoning_effort": "none"}, {"reasoning_effort": "high"}),
        ("fireworks", "accounts/fireworks/models/minimax-m3p1-flash",
         {"reasoning_effort": "none"}, {"reasoning_effort": "high"}),
        ("together", "deepseek-ai/DeepSeek-V4.1-Flash-1017", {"reasoning": {"enabled": False}}, None),
        ("together", "moonshotai/Kimi-K3.1-Pro", None, None),
        ("together", "google/gemma-4-26B-A4B-it", None, None),
    ])
    def test_wire_params(self, kind, model_id, quick, normal):
        model = next(m for m in starter_models(kind, "p") if m.model_id == model_id)
        reasoning = model.reasoning
        config = SimpleNamespace(
            extra_body=None, reasoning_control=None if reasoning.control == "none" else reasoning.control,
            reasoning_method=None, reasoning_level=None, reasoning_default=reasoning.default,
            reasoning_quick_task=reasoning.quick_task, reasoning_wire_levels=reasoning.wire_levels,
        )
        off = {"chat_template_kwargs": {"enable_thinking": False}}
        assert _apply_endpoint_reasoning(config, off, None) == quick
        on = {"chat_template_kwargs": {"enable_thinking": True}}
        assert _apply_endpoint_reasoning(config, on, None) == normal

    def test_saved_models_validate(self):
        for kind in STARTER_MODELS:
            for model in starter_models(kind, "p"):
                LLMProviderModelConfig.model_validate(model.model_dump())
