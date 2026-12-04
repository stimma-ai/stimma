"""Turning on a model behind an API key fills model roles that have nothing to run."""
from __future__ import annotations

from config import LLMProviderConfig, LLMProviderModelConfig
from tests.test_ai_connection_picker import World, world  # noqa: F401  (fixture)


def keyed_provider() -> LLMProviderConfig:
    return LLMProviderConfig(
        id="openrouter-abc", kind="openrouter", name="OpenRouter",
        base_url="https://openrouter.example/api/v1", api_key="test-key",
        models=[LLMProviderModelConfig(
            id="openrouter-abc:vendor/model-a", model_id="vendor/model-a", name="Model A",
            max_context_tokens=128_000, enabled=False, last_test_passed=True,
        )],
    )


async def test_first_model_turned_on_behind_a_key_fills_roles(world, monkeypatch):  # noqa: F811
    import routes.models as models_route

    world.roles.update({role: "missing-provider:gone" for role in world.roles})
    provider = keyed_provider()
    world.settings.llm_providers.append(provider)
    monkeypatch.setattr(models_route, "_validated_models",
                        lambda p, rows: [LLMProviderModelConfig(**row) for row in rows])
    on = provider.models[0].model_dump()
    on["enabled"] = True
    await models_route.update_llm_provider(
        "openrouter-abc", models_route.ProviderUpdateRequest(models=[on]),
    )
    assert set(world.roles.values()) == {"openrouter-abc:vendor/model-a"}
