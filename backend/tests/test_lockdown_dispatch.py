"""Privacy Lockdown: hosted choices degrade to local models, and dispatch refuses the rest.

A saved Fast choice, a project override or a flow's model on a hosted
connection, a plan or Stimma Cloud runs on a local model instead, the way any
choice that can't run yields. With nothing local, it fails with the lockdown
error. Whatever still reaches dispatch with a hosted model is refused there,
before any request, pacing turn or sign-in token. Nothing here reaches a
network: every transport is a recording stand-in.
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


def _no_local(world):
    world.settings.llm_providers = [p for p in world.settings.llm_providers if p.kind != "local"]


def _config(kind, url="https://example.com/v1"):
    return LLMEndpointConfig(url=url, model="m", provider_kind=kind, api_key="captured")


# -- saved choices degrade to a local model ------------------------------------

@pytest.mark.parametrize("pin", [HOSTED, CHATGPT, CLAUDE, "stimma:claude-opus-5-5"])
async def test_a_fast_pin_on_a_hosted_model_runs_on_the_local_model(world, pin):
    world.settings.roles["quick_task"] = pin
    config = await llm_resolver.get_effective_llm_config("quick_task")
    assert (config.provider_kind, config.model) == ("local", "qwen")
    with pytest.raises(AssertionError, match="a request went out"):
        await llm.llm_complete_text(config, _messages())
    assert world.seen == ["request"]   # to the local model: no token, no pacing turn


async def test_a_hosted_project_override_runs_on_the_local_model(world):
    world.settings.roles["quick_task"] = HOSTED
    assert await llm_resolver.resolve_role_model_slug("quick_task", project_slug=CHATGPT) == LOCAL


@pytest.mark.parametrize("named", [HOSTED, CLAUDE, "stimma:claude-opus-5-5"])
async def test_a_hosted_flow_model_runs_on_the_local_model(world, named):
    config = await llm_resolver.get_chat_llm_config(named, role="flow")
    assert (config.provider_kind, config.model) == ("local", "qwen")
    assert world.seen == []


async def test_with_nothing_local_a_hosted_fast_pin_is_the_lockdown_error(world):
    _no_local(world)
    for pin in (HOSTED, CHATGPT, "stimma:claude-opus-5-5"):
        world.settings.roles["quick_task"] = pin
        with pytest.raises(LLMPrivacyLockdownError) as refused:
            await llm_resolver.get_effective_llm_config("quick_task")
        assert str(refused.value) == "Hosted models unavailable while Privacy Lockdown is enabled."
    assert world.seen == []


async def test_with_nothing_local_a_hosted_flow_model_is_the_lockdown_error(world):
    _no_local(world)
    for named in (HOSTED, CLAUDE, CHATGPT):
        with pytest.raises(LLMPrivacyLockdownError):
            await llm_resolver.get_chat_llm_config(named, role="flow")
    assert world.seen == []


async def test_a_chat_set_to_a_hosted_model_moves_to_automatic_as_before(world):
    """Unchanged: a chat's own hosted choice yields down to Automatic, which runs locally."""
    from agent_runtime.routing import IN_PROCESS, chat_route

    assert llm_resolver.resolve_chat_model_slug(HOSTED, None) == "auto"
    world.settings.roles["chat"] = CLAUDE
    route = await chat_route(None, SimpleNamespace(model_slug=CLAUDE, project_id=None, reasoning_effort=None))
    assert (route.kind, route.model_id) == (IN_PROCESS, LOCAL)


# -- dispatch refuses whatever hosted model still reaches it -------------------

async def test_a_hosted_config_is_refused_at_dispatch(world):
    with pytest.raises(LLMPrivacyLockdownError) as refused:
        await llm.llm_completion(_config("openrouter"), _messages(), small_call=False)
    assert refused.value.code == "llm_privacy_lockdown"
    assert world.seen == []


async def test_the_refusal_is_both_typed_errors_callers_already_catch(world):
    with pytest.raises(LLMUnavailableError):
        await llm.llm_completion(_config("openrouter"), _messages())
    with pytest.raises(PrivacyLockdownError):
        await llm.llm_completion(_config("openrouter"), _messages())


async def test_a_plan_config_takes_no_pacing_turn_and_starts_no_program(world):
    """A config captured before lockdown (a running flow) stops at dispatch."""
    for kind in ("chatgpt", "claude"):
        with pytest.raises(LLMPrivacyLockdownError):
            await llm.llm_completion(_config(kind), _messages(), small_call=True)
        with pytest.raises(LLMPrivacyLockdownError):
            async for _ in llm.llm_stream_text(_config(kind), _messages()):
                pass
    assert world.seen == []


async def test_stimma_cloud_is_refused_at_dispatch(world):
    with pytest.raises(LLMPrivacyLockdownError):
        await llm.llm_completion(LLMEndpointConfig(url="https://api.stimma.ai/api/llm/v1", model="agent"), _messages())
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
        llm_resolver.refuse_under_lockdown(_config(kind))
    llm_resolver.refuse_under_lockdown(LLMEndpointConfig(url="https://api.stimma.ai/api/llm/v1"))


async def test_a_chat_turn_refused_at_dispatch_ends_with_the_lockdown_card(world):
    from agent_runtime.drivers.pydantic_ai import turn_error

    with pytest.raises(LLMPrivacyLockdownError) as refused:
        await llm.llm_completion(_config("claude"), _messages(), small_call=False)
    assert turn_error(refused.value).error_type == "llm_privacy_lockdown"
    assert world.seen == []


# -- older endpoint settings: local only by their host --------------------------

@pytest.mark.parametrize("url", [
    "http://localhost:8000/v1", "http://127.0.0.1:8000/v1", "http://[::1]:8000/v1", "http://192.168.1.20:8000/v1",
    "http://10.0.0.5/v1", "http://172.16.3.4/v1", "http://169.254.10.10/v1", "http://[fe80::1]/v1",
    "http://box.local:8000/v1", "http://gpu-box:8000/v1", "http://box.lan:8000/v1", "http://100.101.102.103:8000/v1", "http://gpu-box.example-tail.ts.net:8000/v1",
    "http://[fd7a:115c:a1e0::1]:8000/v1",
])
def test_an_older_endpoint_on_the_persons_own_network_is_local(world, url):
    llm_resolver.refuse_under_lockdown(LLMEndpointConfig(url=url, model="m"))


@pytest.mark.parametrize("url", [
    "https://openrouter.ai/api/v1", "https://api.openai.com/v1", "http://8.8.8.8/v1", "http://100.128.0.1/v1",
    "https://models.example.com/v1", "https://api.stimma.ai/api/llm/v1", "http://notts.net.example.com/v1", "",
    "http://[2606:4700::1111]/v1",
])
def test_an_older_endpoint_anywhere_else_is_hosted(world, url):
    with pytest.raises(LLMPrivacyLockdownError):
        llm_resolver.refuse_under_lockdown(LLMEndpointConfig(url=url, model="m"))


def test_a_local_connection_is_local_wherever_it_points(world):
    llm_resolver.refuse_under_lockdown(_config("local", url="https://models.example.com/v1"))


def _older_endpoint(world, url):
    endpoint = LLMEndpointConfig(url=url, model="older")
    world.settings.get_llm_role_config = lambda role: SimpleNamespace(endpoint=endpoint)
    return endpoint


@pytest.mark.parametrize("slot", ["auto", "local", HOSTED])
async def test_an_older_hosted_endpoint_is_never_chosen_under_lockdown(world, slot):
    _no_local(world)
    _older_endpoint(world, "https://openrouter.ai/api/v1")
    world.settings.roles["quick_task"] = slot
    with pytest.raises(LLMUnavailableError):
        await llm_resolver.get_effective_llm_config("quick_task")
    with pytest.raises(LLMUnavailableError):
        await llm_resolver.get_chat_llm_config(slot, role="flow")
    assert world.seen == []


async def test_an_older_endpoint_on_the_tailnet_still_stands_in(world):
    _no_local(world)
    endpoint = _older_endpoint(world, "http://100.101.102.103:8000/v1")
    world.settings.roles["quick_task"] = HOSTED
    assert await llm_resolver.get_effective_llm_config("quick_task") is endpoint


async def test_an_older_hosted_endpoint_is_refused_at_dispatch(world):
    with pytest.raises(LLMPrivacyLockdownError):
        await llm.llm_complete_text(LLMEndpointConfig(url="https://openrouter.ai/api/v1", model="m"), _messages())
    assert world.seen == []
