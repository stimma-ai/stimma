"""Plan models in the model pickers, model slots a new connection fills, and AI readiness."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_connections import picker, programs
from ai_connections.base import Model
from config import LLMProviderConfig, LLMProviderModelConfig, LLMRoleConfig, slot_for_role

SLOTS = ("agent", "fast")


def claude_models() -> list[Model]:
    return [
        Model(id="claude-opus-9-1", name="Opus 9.1", series="opus", efforts=["low", "medium", "high", "max"],
              default_for=["agent"]),
        Model(id="claude-sonnet-9-0", name="Sonnet 9", series="sonnet", efforts=["low", "medium", "high"]),
        Model(id="claude-haiku-9-0", name="Haiku 9", series="haiku", default_for=["fast"]),
    ]


def local_provider(**overrides) -> LLMProviderConfig:
    provider = LLMProviderConfig(
        id="local-box", kind="local", name="box", base_url="http://llmbox.local:8080/v1",
        models=[LLMProviderModelConfig(id="local-box:qwen", model_id="qwen", name="Qwen",
                                       max_context_tokens=32_000, last_test_passed=True)],
    )
    for key, value in overrides.items():
        setattr(provider, key, value)
    return provider


class World:
    """One settings object shared by the resolver, the routes and the slot writer."""

    def __init__(self, providers=None, slots=None):
        self.roles = {slot: "auto" for slot in SLOTS}
        self.roles.update(slots or {})
        self.saves = 0
        self.settings = SimpleNamespace(
            llm_providers=list(providers or []),
            llm_reasoning_levels={},
            llm_model_prompts={},
            llms={"agent": LLMRoleConfig(source="auto"), "agent-fast": LLMRoleConfig(source="auto")},
            cloud=SimpleNamespace(base_url="https://cloud.example"),
            get_role_model_slug=lambda role, profile_id=None: self.roles.get(slot_for_role(role), "auto"),
            get_role_effort=lambda role, profile_id=None: None,
            get_llm_role_config=lambda role: LLMRoleConfig(source="auto"),
        )

    def save_providers(self, providers, replaces=None):
        self.saves += 1
        self.settings.llm_providers = providers


@pytest.fixture
def world(monkeypatch, tmp_path):
    import firebase_auth
    import llm_resolver
    import routes.models as models_route

    w = World()
    monkeypatch.setenv("STIMMA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(llm_resolver, "get_settings", lambda: w.settings)
    monkeypatch.setattr(models_route, "get_settings", lambda: w.settings)
    monkeypatch.setattr(models_route, "_save_providers", w.save_providers)
    monkeypatch.setattr(picker, "set_roles", lambda assignments: w.roles.update(assignments))
    monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: False)
    monkeypatch.setattr("auth_storage.load_auth_state", lambda: None)

    async def no_token():
        return None

    monkeypatch.setattr(firebase_auth, "get_valid_id_token", no_token)
    return w


class TestPlanModelsInPickers:
    async def test_connected_plan_models_show_under_their_plan(self, world):
        import routes.models as models_route

        provider = picker.sync_models("claude", claude_models())
        assert provider.kind == "claude" and provider.name == "Claude"
        assert [m.id for m in provider.models] == [
            "claude-plan:claude-opus-9-1", "claude-plan:claude-sonnet-9-0", "claude-plan:claude-haiku-9-0"]
        opus = provider.models[0]
        assert opus.model_vendor == "anthropic" and opus.reasoning.levels == ["low", "medium", "high", "max"]
        assert opus.reasoning.default == "medium"

        payload = await models_route.get_available_models()
        plan = [m for m in payload["models"] if m.get("provider_kind") == "claude"]
        assert [(m["name"], m["available"]) for m in plan] == [
            ("Opus 9.1", True), ("Sonnet 9", True), ("Haiku 9", True)]
        auto = payload["models"][0]
        assert auto["available"] is False, "automatic selection never picks a plan Stimma can't run yet"
        assert payload["llm_configured"] is True

    async def test_sync_is_quiet_when_nothing_changed_and_sign_out_removes(self, world):
        picker.sync_models("antigravity", [Model(id="gemini-5-neon", name="Gemini 5 Neon", series="neon")])
        saves = world.saves
        picker.sync_models("antigravity", [Model(id="gemini-5-neon", name="Gemini 5 Neon", series="neon")])
        assert world.saves == saves
        picker.remove_models("antigravity")
        assert world.settings.llm_providers[0].deleted_at

    async def test_choosing_a_plan_model_fails_with_one_plain_sentence(self, world):
        import llm_resolver

        picker.sync_models("claude", claude_models())
        with pytest.raises(llm_resolver.LLMUnavailableError) as raised:
            await llm_resolver.get_chat_llm_config("claude-plan:claude-opus-9-1")
        assert raised.value.code == "llm_plan_not_ready"
        assert str(raised.value) == (
            "Chatting through your Claude plan isn't available in this version yet; choose another model.")

    async def test_background_roles_fall_back_to_a_model_that_runs(self, world):
        import llm_resolver

        world.settings.llm_providers.append(local_provider())
        picker.sync_models("claude", claude_models())
        world.roles["fast"] = "claude-plan:claude-haiku-9-0"
        config = await llm_resolver.get_effective_llm_config("quick_task")
        assert config.model == "qwen"

    async def test_program_plans_have_no_public_model_list(self, world):
        from fastapi import HTTPException

        import routes.models as models_route

        provider = picker.sync_models("claude", claude_models())
        with pytest.raises(HTTPException) as raised:
            await models_route._discover_provider_models(provider)
        assert raised.value.status_code == 400


class TestRolesOnConnect:
    async def test_new_plan_fills_both_unset_slots(self, world):
        await picker.plan_connected("claude", claude_models())
        assert world.roles == {
            "agent": "claude-plan:claude-opus-9-1", "fast": "claude-plan:claude-haiku-9-0",
        }

    async def test_a_slot_the_person_set_is_never_replaced(self, world):
        world.settings.llm_providers.append(local_provider())
        world.roles.update({"agent": "local-box:qwen", "fast": "gone-box:old-model"})
        await picker.plan_connected("claude", claude_models())
        # A choice that can't run yields only for each run; the saved one stays.
        assert world.roles == {"agent": "local-box:qwen", "fast": "gone-box:old-model"}

    @pytest.mark.parametrize("cloud_chat,signed_in,lockdown", [
        (True, True, False),   # runs as pinned, even with the same model on an API key
        (True, False, False),  # can't run now: signed out
        (True, True, True),    # can't run now: Privacy Lockdown
        (False, False, False), # off: yields for now, comes back when turned on
    ])
    async def test_a_cloud_pin_is_kept_whether_or_not_it_can_run(
            self, world, monkeypatch, cloud_chat, signed_in, lockdown):
        import llm_resolver

        cloud = "stimma:claude-opus-5-5"
        monkeypatch.setattr(llm_resolver, "cloud_chat_enabled", lambda profile_id=None: cloud_chat)
        monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: lockdown)
        if signed_in:
            monkeypatch.setattr("auth_storage.load_auth_state", lambda: {"credits": 0, "ever_had_credits": True})
        world.settings.llm_providers.append(local_provider())
        llm_resolver.set_catalog_cache([{"slug": cloud, "name": "Opus", "model_vendor": "anthropic",
                                         "canonical_model_id": "anthropic:claude-opus-5-5"}])
        try:
            world.roles.update({"agent": cloud})
            await picker.plan_connected("claude", claude_models())
        finally:
            llm_resolver.set_catalog_cache([])
        assert world.roles["agent"] == cloud

    async def test_only_an_automatic_slot_that_finds_nothing_is_filled(self, world):
        world.roles.update({"agent": "gone-box:old-model"})
        await picker.plan_connected("claude", claude_models())
        assert world.roles == {"agent": "gone-box:old-model", "fast": "claude-plan:claude-haiku-9-0"}

    async def test_automatic_that_finds_a_model_counts_as_set(self, world):
        world.settings.llm_providers.append(local_provider())
        await picker.plan_connected("claude", claude_models())
        assert world.roles == {"agent": "auto", "fast": "auto"}

    async def test_automatic_that_runs_on_stimma_cloud_counts_as_set(self, world, monkeypatch):
        import firebase_auth
        import llm_resolver

        async def token(*args, **kwargs):
            return "token"

        monkeypatch.setattr(firebase_auth, "get_valid_id_token", token)
        monkeypatch.setattr(llm_resolver, "cloud_chat_enabled", lambda profile_id=None: True)
        monkeypatch.setattr("auth_storage.load_auth_state", lambda: {"credits": 5, "ever_had_credits": True})
        llm_resolver.set_catalog_cache([{"slug": f"stimma:{m}", "name": m, "model_vendor": "anthropic",
                                         "canonical_model_id": f"anthropic:{m}"}
                                        for m in ("claude-opus-5-5", "claude-haiku-5-5")])
        try:
            assert await picker.roles_without_model() == []
            await picker.plan_connected("claude", claude_models())
        finally:
            llm_resolver.set_catalog_cache([])
        assert world.roles == {"agent": "auto", "fast": "auto"}

    async def test_plan_without_marked_defaults_uses_its_first_model(self, world):
        await picker.plan_connected("antigravity", [Model(id="gemini-5-neon", name="Neon", series="neon")])
        assert set(world.roles.values()) == {"antigravity-plan:gemini-5-neon"}

    async def test_chatgpt_fills_roles_from_its_saved_provider(self, world):
        missing = await picker.roles_without_model()
        world.settings.llm_providers.append(LLMProviderConfig(
            id="chatgpt-abc", kind="chatgpt", name="ChatGPT", base_url="https://api.openai.com/v1",
            models=[LLMProviderModelConfig(id="chatgpt-abc:gpt-9-sol", model_id="gpt-9-sol", name="Sol")]))
        await picker.plan_connected("chatgpt", [
            Model(id="gpt-9-sol", name="Sol", series="sol", default_for=["agent"]),
            Model(id="gpt-9-luna", name="Luna", series="luna", default_for=["fast"]),
        ], missing=missing)
        assert world.roles["agent"] == "chatgpt-abc:gpt-9-sol"
        assert world.roles["fast"] == "chatgpt-abc:gpt-9-luna"

    async def test_turning_on_the_first_local_model_fills_roles(self, world, monkeypatch):
        import routes.models as models_route

        provider = local_provider()
        provider.models[0].enabled = False
        world.settings.llm_providers.append(provider)
        monkeypatch.setattr(models_route, "_validated_models",
                            lambda p, rows: [LLMProviderModelConfig(**row) for row in rows])
        on = provider.models[0].model_dump()
        on["enabled"] = True
        await models_route.update_llm_provider("local-box", models_route.ProviderUpdateRequest(models=[on]))
        assert set(world.roles.values()) == {"local-box:qwen"}

        # A second model turned on later leaves the roles alone.
        second = dict(on, id="local-box:other", model_id="other", name="Other", enabled=True)
        await models_route.update_llm_provider("local-box", models_route.ProviderUpdateRequest(models=[on, second]))
        assert set(world.roles.values()) == {"local-box:qwen"}


class TestReadiness:
    def test_connected_models_and_plans_count_as_ai(self, world, monkeypatch):
        from routes import settings as settings_route

        settings = SimpleNamespace(llm_providers=[])
        assert settings_route._has_connected_ai(settings) is False
        settings.llm_providers = [local_provider()]
        assert settings_route._has_connected_ai(settings) is True
        settings.llm_providers = [local_provider(enabled=False)]
        assert settings_route._has_connected_ai(settings) is False
        programs.set_enabled("antigravity", True)
        assert settings_route._has_connected_ai(SimpleNamespace(llm_providers=[])) is True

    def test_readiness_reports_agent_llm_for_a_local_model(self, world, monkeypatch):
        from routes import settings as settings_route

        monkeypatch.setattr(settings_route, "_has_cloud_balance", lambda: False)
        settings = SimpleNamespace(
            llm_providers=[local_provider()], llms={}, tool_providers=[],
            setup_wizard_seen_version=0, tour_seen_version=0,
        )
        readiness = settings_route._compute_readiness(settings)
        assert readiness.has_agent_llm is True and "agent_llm" not in readiness.missing


class TestLiveListsInPickers:
    """Each plan's recorded live list, reduced to the newest per series, in the pickers."""

    async def test_plans_show_grouped_by_connection_with_defaults_on_the_newest(self, world):
        import routes.models as models_route
        from ai_connections import antigravity, chatgpt, claude
        from tests.test_ai_connection_model_series import agy_fixture, chatgpt_fixture, claude_fixture

        await picker.plan_connected("claude", claude.reduce_models(claude_fixture()))
        assert world.roles == {
            "chat": "claude-plan:claude-opus-5-5", "flow": "claude-plan:claude-opus-5-5",
            "quick_task": "claude-plan:claude-haiku-5-5", "tool_assistant": "claude-plan:claude-haiku-5-5",
        }

        world.roles.update({role: "auto" for role in ROLES})
        world.settings.llm_providers.clear()
        provider = await chatgpt.sync_model_settings(chatgpt_fixture())
        await picker.plan_connected("chatgpt", chatgpt.to_models(chatgpt_fixture()), missing=list(ROLES))
        assert world.roles["chat"] == f"{provider.id}:gpt-6.2-sol"
        assert world.roles["quick_task"] == f"{provider.id}:gpt-6-luna"

        world.roles.update({role: "auto" for role in ROLES})
        world.settings.llm_providers = [p for p in world.settings.llm_providers if p.kind != "chatgpt"]
        await picker.plan_connected("antigravity", antigravity.reduce_models(agy_fixture()))
        assert world.roles["chat"] == "antigravity-plan:gemini-4-neon"
        assert world.roles["tool_assistant"] == "antigravity-plan:gemini-4-hydrogen"

        picker.sync_models("claude", claude.reduce_models(claude_fixture()))
        await chatgpt.sync_model_settings(chatgpt_fixture())
        payload = await models_route.get_available_models()
        groups: dict[str, list[str]] = {}
        for m in payload["models"]:
            if m.get("provider_kind") in ("claude", "chatgpt", "antigravity"):
                groups.setdefault(m["provider_name"], []).append(m["name"])
        assert groups == {
            "Claude": ["Opus 5.5", "Sonnet 5.5", "Haiku 5.5"],
            "ChatGPT": ["GPT-6.2 Sol", "GPT-6.2 Astra", "GPT-6.1 Terra", "GPT-6 Luna"],
            "Antigravity": ["Gemini 4 Neon", "Gemini 4 Hydrogen", "Gemini 4 Carbon"],
        }
