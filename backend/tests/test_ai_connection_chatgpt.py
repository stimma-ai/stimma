"""The ChatGPT plan connection behind /api/ai/connections.

Runs the provider against a fake OpenAI (``httpx.MockTransport``); the model
settings it writes go to an in-memory settings object, never config.yaml.
"""
from types import SimpleNamespace

import pytest

import chatgpt_auth
from ai_connections import get_provider
from ai_connections.chatgpt import ChatGPTProvider, sync_model_settings, to_models
from config import LLMProviderConfig, LLMProviderModelConfig
from tests.helpers import chatgpt_fake
from tests.helpers.chatgpt_fake import FakeOpenAI, callback_url, nonce_of


@pytest.fixture
def fake():
    return FakeOpenAI()


@pytest.fixture
def settings(monkeypatch):
    import routes.models as models_route

    settings = SimpleNamespace(llm_providers=[])
    monkeypatch.setattr(models_route, "get_settings", lambda: settings)
    monkeypatch.setattr(
        models_route, "_save_providers",
        lambda providers: setattr(settings, "llm_providers", providers),
    )
    return settings


@pytest.fixture
def env(monkeypatch, tmp_path, fake, settings):
    from ai_connections import sessions

    sessions.clear()
    store = chatgpt_fake.install(monkeypatch, tmp_path, fake)
    yield store
    sessions.clear()
    chatgpt_auth._token_store.set_override(None)


def _sign_in_of(session):
    return chatgpt_auth._active


class TestShape:
    def test_registered_under_its_kind(self):
        provider = get_provider("chatgpt")
        assert provider.kind == "chatgpt"

    def test_models_are_newest_per_series_with_role_defaults(self):
        entries = [
            {"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol"},
            {"id": "gpt-6.1-sol", "name": "GPT-6.1 Sol"},
            {"id": "gpt-6.2-astra", "name": "GPT-6.2 Astra"},
            {"id": "gpt-6-luna", "name": "GPT-6 Luna", "reasoning_efforts": ["none", "low"]},
            {"id": "gpt-5.5", "name": "GPT-5.5"},
        ]
        models = to_models(entries)
        assert [(m.id, m.series) for m in models] == [
            ("gpt-6.2-sol", "sol"), ("gpt-6.2-astra", "astra"), ("gpt-6-luna", "luna"),
        ]
        assert models[0].name == "GPT-6.2 Sol"
        assert models[0].default_for == ["agent"]
        assert models[2].default_for == ["fast"]
        assert models[2].efforts == ["off", "low"]
        assert "off" not in models[0].efforts

    def test_defaults_fall_back_when_a_series_is_missing(self):
        models = to_models([{"id": "gpt-6.2-astra", "name": "Astra"}, {"id": "gpt-6.1-terra", "name": "Terra"}])
        by_id = {m.id: m.default_for for m in models}
        assert by_id == {"gpt-6.2-astra": ["agent"], "gpt-6.1-terra": ["fast"]}


class TestConnect:
    async def test_desktop_sign_in(self, env, fake, settings):
        provider = ChatGPTProvider()
        session = await provider.connect(headless=False)
        assert session.phase == "signing_in"
        assert session.auth_url.startswith(chatgpt_auth.AUTHORIZE_URL)
        assert session.input is None
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        chatgpt_auth.submit_callback_url(sign_in, callback_url(sign_in))
        from ai_connections import sessions

        await sessions.get(session.id).task
        assert session.phase == "done"
        assert sessions.active("chatgpt") is None
        assert session.error is None

        status = await provider.status()
        assert status.state == "connected"
        assert status.account == "someone@example.com"
        assert status.plan == "Plus"
        assert status.manage_usage_url == "https://chatgpt.com/settings/usage"
        assert status.program is None
        assert status.limit is None
        # The plan's models are now in the pickers.
        [entry] = settings.llm_providers
        assert entry.kind == "chatgpt" and entry.api_key is None
        assert entry.base_url == "https://api.openai.com/v1"
        assert [m.model_id for m in entry.models] == [
            "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna",
        ]

    async def test_headless_sign_in_by_pasting_the_address(self, env, fake):
        provider = ChatGPTProvider()
        session = await provider.connect(headless=True)
        assert session.phase == "waiting_for_input"
        assert session.input.kind == "url"
        assert session.input.prompt == "Paste the address of the page you land on."
        assert session.auth_url
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)

        session = await provider.submit_input(session, "http://127.0.0.1:1/auth/callback?code=x&state=y")
        assert session.phase == "waiting_for_input"
        assert session.message

        session = await provider.submit_input(session, callback_url(sign_in))
        assert session.phase == "done"
        assert session.input is None
        assert (await provider.status()).state == "connected"

    async def test_go_plan_connects(self, env, fake):
        fake.plan = "go"
        provider = ChatGPTProvider()
        session = await provider.connect(headless=True)
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        session = await provider.submit_input(session, callback_url(sign_in))
        assert session.phase == "done"
        status = await provider.status()
        assert status.state == "connected"
        assert status.plan == "Go"

    async def test_ineligible_plan(self, env, fake):
        fake.models_status = 403
        fake.models_body = {"error": {"code": "subscription_sharing_user_not_eligible"}}
        provider = ChatGPTProvider()
        session = await provider.connect(headless=True)
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        session = await provider.submit_input(session, callback_url(sign_in))
        assert session.phase == "error"
        assert session.error.code == "plan_not_supported"
        assert session.error.message == (
            "OpenAI doesn't allow this ChatGPT plan to be used in other apps."
        )
        assert (await provider.status()).state == "signed_out"

    async def test_cancel(self, env, fake):
        provider = ChatGPTProvider()
        session = await provider.connect(headless=False)
        session = await provider.cancel(session)
        assert session.phase == "cancelled"
        assert _sign_in_of(session) is None

    async def test_connect_again_returns_the_running_attempt(self, env, fake):
        from ai_connections import sessions

        provider = ChatGPTProvider()
        first = await provider.connect(headless=False)
        assert await provider.connect(headless=False) is first
        assert sessions.get(first.id).session is first
        await provider.cancel(first)
        second = await provider.connect(headless=True)
        assert second is not first
        await provider.cancel(second)

    async def test_session_never_carries_tokens(self, env, fake):
        provider = ChatGPTProvider()
        session = await provider.connect(headless=True)
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        session = await provider.submit_input(session, callback_url(sign_in))
        text = repr(session.to_dict()) + repr((await provider.status()).to_dict())
        assert "access-1" not in text and "refresh-1" not in text


class TestStatusAndSignOut:
    async def test_signed_out_by_default(self, env):
        status = await ChatGPTProvider().status()
        assert status.state == "signed_out"
        assert status.account is None

    async def test_limit_is_reported(self, env, fake):
        provider = ChatGPTProvider()
        session = await provider.connect(headless=True)
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        await provider.submit_input(session, callback_url(sign_in))
        chatgpt_auth.note_usage_limit(resets_at="2999-01-01T00:00:00+00:00")
        status = await provider.status()
        assert status.limit.resets_at == "2999-01-01T00:00:00+00:00"

    async def test_sign_out(self, env, fake, settings):
        provider = ChatGPTProvider()
        session = await provider.connect(headless=True)
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        await provider.submit_input(session, callback_url(sign_in))

        status = await provider.sign_out()
        assert status.state == "signed_out"
        assert status.error is None
        assert fake.calls("/oauth/revoke")
        assert settings.llm_providers[0].deleted_at
        assert (await provider.status()).state == "signed_out"

    async def test_models_come_from_the_live_list(self, env, fake):
        provider = ChatGPTProvider()
        assert await provider.list_models() == []
        session = await provider.connect(headless=True)
        sign_in = _sign_in_of(session)
        fake.nonce = nonce_of(sign_in)
        await provider.submit_input(session, callback_url(sign_in))
        models = await provider.list_models()
        assert [m.id for m in models] == ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna"]


class TestModelSettingsSync:
    async def test_settings_carry_over_to_a_newer_version(self, settings):
        settings.llm_providers = [LLMProviderConfig(
            id="plan", kind="chatgpt", name="ChatGPT",
            base_url="https://chatgpt.com/backend-api/codex",
            models=[LLMProviderModelConfig(
                id="plan:gpt-6.1-sol", model_id="gpt-6.1-sol", name="Old Sol",
                enabled=False, extra_system_prompt="Keep this",
            )],
        )]
        provider = await sync_model_settings([
            {"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol"},
            {"id": "gpt-6-luna", "name": "GPT-6 Luna"},
        ])
        assert provider.base_url == "https://api.openai.com/v1"
        sol = provider.models[0]
        assert sol.model_id == "gpt-6.2-sol"
        assert sol.enabled is False
        assert sol.extra_system_prompt == "Keep this"

    async def test_plan_without_usable_models_is_rejected(self, settings):
        with pytest.raises(ValueError):
            await sync_model_settings([{"id": "gpt-5.5", "name": "GPT-5.5"}])


def _profile(slots: dict[str, str]):
    from config import ProfileAgentConfig

    agent = ProfileAgentConfig.model_validate({"models": {k: {"model": s} for k, s in slots.items()}})
    return SimpleNamespace(id="default", agent=agent)


class TestSavedListMatchesThePickers:
    """The account's saved list is what the pickers are rebuilt from, so it never falls behind them."""

    @pytest.fixture
    def signed_in(self, env, fake, settings, monkeypatch):
        from ai_connections import picker, sessions

        saved = {}
        settings.profiles = []
        settings.saved = saved
        monkeypatch.setattr(picker, "save_profile_agents", saved.update)

        async def nothing_missing():
            return []

        async def connected(*args, **kwargs):
            pass

        monkeypatch.setattr(picker, "roles_without_model", nothing_missing)
        monkeypatch.setattr(picker, "plan_connected", connected)

        async def sign_in():
            provider = ChatGPTProvider()
            session = await provider.connect(headless=False)
            attempt = _sign_in_of(session)
            fake.nonce = nonce_of(attempt)
            chatgpt_auth.submit_callback_url(attempt, callback_url(attempt))
            await sessions.get(session.id).task
            return session

        return sign_in

    async def test_a_new_series_list_never_rolls_back_a_newer_list(self, signed_in, fake, settings, monkeypatch):
        import routes.models as models_route
        from ai_connections import picker

        older = {"models": [m for m in chatgpt_fake.MODEL_LIST["models"] if m["slug"] != "gpt-6.2-sol"]}
        fake.models_body = older
        assert (await signed_in()).phase == "done"
        [entry] = settings.llm_providers
        assert entry.models[0].model_id == "gpt-6.1-sol"
        settings.profiles = [_profile({"agent": f"{entry.id}:gpt-6.1-sol"})]

        # The plan gains Sol 6.2; the pickers' periodic refresh picks it up and the Agent slot follows.
        fake.models_body = chatgpt_fake.MODEL_LIST
        monkeypatch.setattr(models_route, "_chatgpt_catalog_refreshed", {})
        await models_route._refresh_stale_chatgpt_catalog()
        assert settings.llm_providers[0].models[0].model_id == "gpt-6.2-sol"
        assert settings.saved["default"]["models"]["agent"]["model"] == f"{entry.id}:gpt-6.2-sol"
        assert "gpt-6.2-sol" in [m["id"] for m in chatgpt_auth.load_account().models]

        # A new series list rebuilds the pickers from the saved list: Sol stays 6.2.
        await picker.series_list_changed()
        assert settings.llm_providers[0].models[0].model_id == "gpt-6.2-sol"

        # Even a saved list left behind by an older Stimma never rolls it back.
        account = chatgpt_auth.load_account()
        account.models = [{"id": m["slug"], "name": m["display_name"]} for m in older["models"]
                          if m["visibility"] == "list"]
        chatgpt_auth.save_account(account)
        await picker.series_list_changed()
        assert settings.llm_providers[0].models[0].model_id == "gpt-6.2-sol"

    async def test_retiring_every_model_clears_the_pickers_and_stays_connected(self, signed_in, fake, settings,
                                                                               monkeypatch):
        import routes.models as models_route

        assert (await signed_in()).phase == "done"
        assert settings.llm_providers[0].models
        # The plan now lists only models Stimma retired.
        fake.models_body = {"models": [m for m in chatgpt_fake.MODEL_LIST["models"]
                                       if m["slug"].startswith("gpt-5")]}
        monkeypatch.setattr(models_route, "_chatgpt_catalog_refreshed", {})
        await models_route._refresh_stale_chatgpt_catalog()
        [entry] = settings.llm_providers
        assert entry.models == [] and not entry.deleted_at
        assert (await ChatGPTProvider().status()).state == "connected"

    async def test_a_series_list_retiring_every_model_clears_the_pickers(self, signed_in, settings, monkeypatch):
        from ai_connections import model_series, picker

        assert (await signed_in()).phase == "done"
        manifest = model_series.load_bundled()
        manifest["plans"]["chatgpt"]["retired"] = ["gpt-*"]
        monkeypatch.setattr(model_series.store, "_data", manifest)
        await picker.series_list_changed()
        [entry] = settings.llm_providers
        assert entry.models == [] and not entry.deleted_at


class TestCancelWhileFinishing:
    @pytest.mark.parametrize("waiting_in", ["series list", "roles"])
    async def test_cancel_during_a_wait_saves_nothing(self, env, fake, settings, monkeypatch, waiting_in):
        import asyncio

        from ai_connections import model_series, picker, sessions

        entered, release = asyncio.Event(), asyncio.Event()

        async def wait():
            entered.set()
            await release.wait()
            return []

        async def nothing_missing():
            return []

        connected = []

        async def plan_connected(*args, **kwargs):
            connected.append(True)

        monkeypatch.setattr(model_series, "refresh", wait if waiting_in == "series list" else _no_change)
        monkeypatch.setattr(picker, "roles_without_model", wait if waiting_in == "roles" else nothing_missing)
        monkeypatch.setattr(picker, "plan_connected", plan_connected)
        provider = ChatGPTProvider()
        session = await provider.connect(headless=False)
        attempt = _sign_in_of(session)
        fake.nonce = nonce_of(attempt)
        chatgpt_auth.submit_callback_url(attempt, callback_url(attempt))
        await asyncio.wait_for(entered.wait(), 5)
        cancelling = asyncio.create_task(provider.cancel(session))
        await asyncio.sleep(0)
        release.set()
        await cancelling
        await sessions.get(session.id).task
        assert session.phase == "cancelled"
        assert settings.llm_providers == [] and connected == []


async def _no_change(*args, **kwargs):
    return False
