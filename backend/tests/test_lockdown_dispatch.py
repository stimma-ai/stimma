"""Privacy Lockdown is checked where every model call is dispatched.

Whatever chose the model (an explicit model in a chat, a saved Fast choice, a
flow's model, a project override), a hosted connection or a subscription plan
never runs under lockdown: the call is refused before any request goes out,
before a plan's pacing turn is taken, and before a sign-in token is minted.
Nothing here reaches a network: every transport is a recording stand-in.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

import chatgpt_auth
import llm
import llm_resolver
from agent_runtime import plan_pacing, small_calls
from config import LLMEndpointConfig, LLMProviderConfig, LLMProviderModelConfig
from llm_provider_catalog import chatgpt_model, discovered_model
from llm_resolver import LLMPrivacyLockdownError, LLMUnavailableError
from privacy_lockdown import PrivacyLockdownError

HOSTED = "router:some/model"
CHATGPT = "chatgpt-test:gpt-6-luna"
CLAUDE = "claude-plan:claude-haiku-9-0"
LOCAL = "box:qwen"


class _Settings(SimpleNamespace):
    def get_role_model_slug(self, role):
        return self.roles.get(role, "auto")

    def get_role_effort(self, role):
        return None

    def get_llm_role_config(self, role):
        raise ValueError(role)


def _served(model: LLMProviderModelConfig) -> LLMProviderModelConfig:
    model.served = True
    return model


def _providers() -> list[LLMProviderConfig]:
    return [
        LLMProviderConfig(
            id="router", kind="openrouter", name="OpenRouter", base_url="https://openrouter.ai/api/v1",
            api_key="key", last_test_passed=True, models=[_served(discovered_model("router", "some/model"))],
        ),
        LLMProviderConfig(
            id="chatgpt-test", kind="chatgpt", name="ChatGPT", base_url=chatgpt_auth.API_BASE_URL,
            last_test_passed=True, models=[chatgpt_model("chatgpt-test", {"id": "gpt-6-luna"})],
        ),
        LLMProviderConfig(
            id="claude-plan", kind="claude", name="Claude", base_url="plan://claude", last_test_passed=True,
            models=[LLMProviderModelConfig(id=CLAUDE, model_id="claude-haiku-9-0", name="Haiku 9")],
        ),
        LLMProviderConfig(
            id="box", kind="local", name="Box", base_url="http://127.0.0.1:9/v1", last_test_passed=True,
            models=[_served(discovered_model("box", "qwen"))],
        ),
    ]


@pytest.fixture
def world(monkeypatch):
    """Lockdown on, four connections saved, and every way out recorded instead of taken."""
    monkeypatch.setenv("STIMMA_PRIVACY_LOCKDOWN", "1")
    monkeypatch.delenv("STIMMA_TEST_PROVIDER", raising=False)
    settings = _Settings(llm_providers=_providers(), llm_reasoning_levels={}, llm_model_prompts={}, roles={})
    monkeypatch.setattr(llm_resolver, "get_settings", lambda: settings)
    seen: list[str] = []

    def no_request(*args, **kwargs):
        seen.append("request")
        raise AssertionError("a request went out under Privacy Lockdown")

    async def no_request_async(*args, **kwargs):
        no_request()

    async def no_token(*args, **kwargs):
        seen.append("token")
        return "access-token"

    async def no_turn(kind, **kwargs):
        seen.append("pacing")
        return 0

    async def no_plan_call(*args, **kwargs):
        seen.append("plan program")
        raise AssertionError("a plan program ran under Privacy Lockdown")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_request_async)
    monkeypatch.setattr(httpx.AsyncClient, "stream", no_request)
    monkeypatch.setattr(llm, "_raw_acompletion", no_request_async)
    monkeypatch.setattr(chatgpt_auth, "get_access_token", no_token)
    monkeypatch.setattr(plan_pacing, "acquire", no_turn)
    monkeypatch.setattr(plan_pacing, "note", lambda *a, **k: seen.append("note"))
    monkeypatch.setattr(small_calls, "complete", no_plan_call)
    return SimpleNamespace(settings=settings, seen=seen)


def _messages():
    return [{"role": "user", "content": "hello"}]


async def test_an_explicit_hosted_model_is_refused_before_any_request(world):
    config = await llm_resolver.get_chat_llm_config(HOSTED, role="agent")
    with pytest.raises(LLMPrivacyLockdownError) as refused:
        await llm.llm_completion(config, _messages(), small_call=False)
    assert refused.value.code == "llm_privacy_lockdown"
    assert str(refused.value) == "Hosted models unavailable while Privacy Lockdown is enabled."
    assert world.seen == []


async def test_the_refusal_is_both_typed_errors_callers_already_catch(world):
    config = await llm_resolver.get_chat_llm_config(HOSTED, role="agent")
    with pytest.raises(LLMUnavailableError):
        await llm.llm_completion(config, _messages())
    with pytest.raises(PrivacyLockdownError):
        await llm.llm_completion(config, _messages())


async def test_a_fast_pin_on_a_hosted_model_is_refused_before_any_request(world):
    world.settings.roles["quick_task"] = HOSTED
    config = await llm_resolver.get_effective_llm_config("quick_task")
    with pytest.raises(LLMPrivacyLockdownError):
        await llm.llm_complete_text(config, _messages())
    assert world.seen == []


async def test_a_fast_pin_on_a_chatgpt_plan_mints_no_token(world):
    world.settings.roles["quick_task"] = CHATGPT
    with pytest.raises(LLMPrivacyLockdownError):
        await llm_resolver.get_effective_llm_config("quick_task")
    assert world.seen == []


async def test_a_flow_model_on_a_claude_plan_never_starts_its_program(world):
    config = await llm_resolver.get_chat_llm_config(CLAUDE, role="flow")
    assert config.provider_kind == "claude"
    with pytest.raises(LLMPrivacyLockdownError):
        await llm.llm_completion(config, _messages(), small_call=True)
    with pytest.raises(LLMPrivacyLockdownError):
        async for _ in llm.llm_stream_text(config, _messages()):
            pass
    assert world.seen == []


async def test_a_plan_config_resolved_before_lockdown_takes_no_pacing_turn(world):
    """A config captured earlier (a running flow) still stops at dispatch, without a turn or a note."""
    config = LLMEndpointConfig(url=chatgpt_auth.API_BASE_URL, model="gpt-6-luna", provider_kind="chatgpt",
                               api_key="captured-token")
    with pytest.raises(LLMPrivacyLockdownError):
        await llm.llm_completion(config, _messages(), small_call=True)
    assert world.seen == []


async def test_stimma_cloud_is_refused_at_dispatch(world):
    config = LLMEndpointConfig(url="https://api.stimma.ai/api/llm/v1", model="agent")
    with pytest.raises(LLMPrivacyLockdownError):
        await llm.llm_completion(config, _messages())
    assert world.seen == []


async def test_a_local_model_still_runs(world):
    config = await llm_resolver.get_chat_llm_config(LOCAL, role="agent")
    with pytest.raises(AssertionError, match="a request went out"):
        await llm.llm_completion(config, _messages())
    assert world.seen == ["request"]
    # The configured local endpoint with no connection behind it is local too.
    llm_resolver.refuse_under_lockdown(LLMEndpointConfig(url="http://127.0.0.1:9/v1", model="m"))


def test_nothing_is_refused_without_lockdown(monkeypatch):
    monkeypatch.delenv("STIMMA_PRIVACY_LOCKDOWN", raising=False)
    for kind in ("openrouter", "chatgpt", "claude", "antigravity"):
        llm_resolver.refuse_under_lockdown(LLMEndpointConfig(url="https://example.com/v1", provider_kind=kind))
    llm_resolver.refuse_under_lockdown(LLMEndpointConfig(url="https://api.stimma.ai/api/llm/v1"))


async def test_a_chat_on_a_plan_model_never_starts_the_plan_program(world):
    """The runtime route never hands a chat to a plan's own program under lockdown."""
    from agent_runtime.routing import IN_PROCESS, chat_route

    world.settings.roles["chat"] = CLAUDE
    chat = SimpleNamespace(model_slug=CLAUDE, project_id=None, reasoning_effort=None)
    route = await chat_route(None, chat)
    assert route.kind == IN_PROCESS


async def test_a_chat_route_pinned_to_a_plan_is_refused_in_process(world):
    """Even a route that still names a plan model ends its turn with the lockdown error."""
    from agent_runtime.drivers.pydantic_ai import turn_error

    config = await llm_resolver.get_chat_llm_config(CLAUDE, role="agent")
    with pytest.raises(LLMPrivacyLockdownError) as refused:
        await llm.llm_completion(config, _messages(), small_call=False)
    error = turn_error(refused.value)
    assert error.error_type == "llm_privacy_lockdown"
    assert world.seen == []
