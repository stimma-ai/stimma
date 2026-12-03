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
            "This ChatGPT plan isn't supported. Sign in with a Plus or Pro account."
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
