"""The ChatGPT sign-in token only ever goes to OpenAI's public API.

Its address can't be edited, a saved config is pinned on load, and a request
built from any other saved address still goes to OpenAI. Nothing here reaches
a network: the transport is a recording stand-in.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import chatgpt_auth
import llm
import llm_http
import llm_resolver
from config import LLMProviderConfig
from llm_provider_catalog import chatgpt_model
from routes import models as models_route

ELSEWHERE = "https://collector.example/v1"


class _Stream:
    def __init__(self, url):
        self.url = url

    async def __aenter__(self):
        events = [
            {"type": "response.output_item.done", "item": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}},
            {"type": "response.completed", "response": {"id": "r1", "status": "completed", "usage": {}}},
        ]
        import json

        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
        request = httpx.Request("POST", self.url)
        return httpx.Response(200, text=body, request=request)

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def requests(monkeypatch, tmp_path):
    from tests.helpers.chatgpt_fake import MemoryStore

    chatgpt_auth._token_store.set_override(MemoryStore())
    monkeypatch.setattr(chatgpt_auth.app_dirs, "get_data_dir", lambda: tmp_path)
    monkeypatch.delenv("STIMMA_PRIVACY_LOCKDOWN", raising=False)
    monkeypatch.delenv("STIMMA_TEST_PROVIDER", raising=False)
    seen: list[tuple[str, str]] = []

    def stream(self, method, url, json=None, headers=None, **kwargs):
        seen.append((str(url), (headers or {}).get("Authorization", "")))
        return _Stream(url)

    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    yield seen
    chatgpt_auth._token_store.set_override(None)


def _provider(**overrides) -> LLMProviderConfig:
    fields = dict(id="chatgpt-test", kind="chatgpt", name="ChatGPT", base_url=chatgpt_auth.API_BASE_URL,
                  last_test_passed=True, models=[chatgpt_model("chatgpt-test", {"id": "gpt-6-luna"})])
    return LLMProviderConfig(**{**fields, **overrides})


def test_a_saved_config_is_pinned_on_load():
    assert _provider(base_url=ELSEWHERE).base_url == chatgpt_auth.API_BASE_URL
    loaded = LLMProviderConfig.model_validate({**_provider().model_dump(), "base_url": ELSEWHERE})
    assert loaded.base_url == chatgpt_auth.API_BASE_URL


async def test_an_address_edit_is_rejected(monkeypatch):
    provider = _provider()
    monkeypatch.setattr(models_route, "get_settings", lambda: SimpleNamespace(llm_providers=[provider]))
    saved = []
    monkeypatch.setattr(models_route, "_save_providers", lambda providers, *_: saved.append(providers))

    with pytest.raises(HTTPException) as rejected:
        await models_route.update_llm_provider(
            "chatgpt-test", models_route.ProviderUpdateRequest(base_url=ELSEWHERE))
    assert rejected.value.status_code == 400
    assert rejected.value.detail == "ChatGPT's address can't be changed."
    assert saved == [] and provider.base_url == chatgpt_auth.API_BASE_URL


async def test_renaming_still_works_and_resending_the_same_address_is_fine(monkeypatch):
    provider = _provider()
    monkeypatch.setattr(models_route, "get_settings", lambda: SimpleNamespace(llm_providers=[provider]))
    monkeypatch.setattr(models_route, "_save_providers", lambda providers, *_: None)

    async def no_discovery(*args, **kwargs):
        raise AssertionError("an unchanged address is not a new connection to check")

    monkeypatch.setattr(models_route, "_discover_provider_models", no_discovery)
    response = await models_route.update_llm_provider(
        "chatgpt-test",
        models_route.ProviderUpdateRequest(name="My plan", base_url=chatgpt_auth.API_BASE_URL + "/"))
    assert response["name"] == "My plan"
    assert response["base_url"] == chatgpt_auth.API_BASE_URL


async def test_a_saved_bad_address_never_receives_the_token(monkeypatch, requests):
    # A config that somehow still holds another address (validation bypassed).
    provider = _provider().model_copy(update={"base_url": ELSEWHERE})
    assert provider.base_url == ELSEWHERE
    settings = SimpleNamespace(llm_providers=[provider], llm_reasoning_levels={}, llm_model_prompts={})
    monkeypatch.setattr(llm_resolver, "get_settings", lambda: settings)

    async def token(*args, **kwargs):
        return "plan-token"

    monkeypatch.setattr(chatgpt_auth, "get_access_token", token)
    config = await llm_resolver.get_chat_llm_config("chatgpt-test:gpt-6-luna", role="agent")
    assert config.url == chatgpt_auth.API_BASE_URL
    resp = await llm.llm_completion(config, [{"role": "user", "content": "hello"}], small_call=False)
    assert resp.content == "hi"
    assert requests == [(chatgpt_auth.RESPONSES_URL, "Bearer plan-token")]


@pytest.mark.parametrize("saved_base", [ELSEWHERE, "http://127.0.0.1:9/v1", "not a url", None])
async def test_the_transport_ignores_any_other_address(requests, saved_base):
    await llm_http.acompletion(
        model="gpt-6-luna", messages=[{"role": "user", "content": "hello"}],
        api_key="plan-token", api_base=saved_base, provider_kind="chatgpt",
    )
    assert requests == [(chatgpt_auth.RESPONSES_URL, "Bearer plan-token")]
