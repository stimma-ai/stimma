"""A fake OpenAI auth server and plan model list for ChatGPT sign-in tests.

Served through ``httpx.MockTransport``; nothing touches the network and no
real account is involved. ID tokens are signed with a throwaway RSA key whose
public half is published on the fake key-set endpoint.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import parse_qs

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import chatgpt_auth

ISSUED_CLIENT_ID = "oaiapp_test123"
KID = "test-key"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks() -> dict[str, Any]:
    numbers = _KEY.public_key().public_numbers()
    return {"keys": [{
        "kty": "RSA", "kid": KID, "alg": "RS256", "use": "sig",
        "n": b64url(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
        "e": b64url(numbers.e.to_bytes(3, "big")),
    }]}


def sign_jwt(claims: dict[str, Any], *, kid: str = KID, key=None) -> str:
    header = b64url(json.dumps({"alg": "RS256", "kid": kid, "typ": "JWT"}).encode())
    payload = b64url(json.dumps(claims).encode())
    signature = (key or _KEY).sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{b64url(signature)}"


def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def id_token(*, client_id: str = ISSUED_CLIENT_ID, nonce: str, sub: str = "user-1",
             email: str = "someone@example.com", plan: Optional[str] = "plus",
             **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": chatgpt_auth.ISSUER, "aud": client_id, "sub": sub, "email": email,
        "iat": now, "exp": now + 3600, "nonce": nonce,
    }
    if plan is not None:
        claims["https://api.openai.com/auth"] = {"chatgpt_plan_type": plan}
    claims.update(overrides)
    return sign_jwt(claims)


MODEL_LIST = {"models": [
    {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list"},
    {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol", "visibility": "list"},
    {"slug": "gpt-6.2-astra", "display_name": "GPT-6.2 Astra", "visibility": "list"},
    {"slug": "gpt-6.1-terra", "display_name": "GPT-6.1 Terra", "visibility": "list"},
    {"slug": "gpt-6-luna", "display_name": "GPT-6 Luna", "visibility": "list"},
    {"slug": "gpt-6.3-luna", "display_name": "GPT-6.3 Luna", "visibility": "hide"},
    {"slug": "gpt-5.5", "display_name": "GPT-5.5", "visibility": "list"},
    {"slug": "gpt-5.3-codex-spark", "display_name": "Spark", "visibility": "list"},
]}


@dataclass
class FakeOpenAI:
    """Scriptable stand-in for auth.openai.com and api.openai.com/v1/models."""

    plan: Optional[str] = "plus"
    scope: str = chatgpt_auth.SCOPES
    sub: str = "user-1"
    email: str = "someone@example.com"
    nonce: Optional[str] = None  # set from the authorize URL by the test
    client_id: str = ISSUED_CLIENT_ID
    models_status: int = 200
    models_body: Any = field(default_factory=lambda: MODEL_LIST)
    refresh_response: Optional[Callable[[dict], httpx.Response]] = None
    revoke_status: int = 200
    refresh_delay: float = 0.0
    requests: list[tuple[str, str, dict]] = field(default_factory=list)
    refresh_counter: int = 0

    def calls(self, path: str) -> list[dict]:
        return [form for method, url, form in self.requests if url.endswith(path)]

    async def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url).split("?")[0]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} if request.content else {}
        self.requests.append((request.method, url, form))
        if url == chatgpt_auth.JWKS_URL:
            return httpx.Response(200, json=jwks())
        if url == chatgpt_auth.DISCOVERY_URL:
            return httpx.Response(200, json={
                "issuer": chatgpt_auth.ISSUER,
                "revocation_endpoint": f"{chatgpt_auth.ISSUER}/api/accounts/oauth/revoke",
            })
        if url == f"{chatgpt_auth.ISSUER}/api/accounts/oauth/revoke":
            return httpx.Response(self.revoke_status)
        if url == chatgpt_auth.MODELS_URL:
            if self.models_status != 200:
                return httpx.Response(self.models_status, json=self.models_body)
            return httpx.Response(200, json=self.models_body)
        if url == chatgpt_auth.TOKEN_URL:
            if form.get("grant_type") == "authorization_code":
                return httpx.Response(200, json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "id_token": id_token(client_id=self.client_id, nonce=self.nonce or "",
                                         sub=self.sub, email=self.email, plan=self.plan),
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": self.scope,
                })
            if form.get("grant_type") == "refresh_token":
                if self.refresh_delay:
                    import asyncio
                    await asyncio.sleep(self.refresh_delay)
                if self.refresh_response is not None:
                    return self.refresh_response(form)
                self.refresh_counter += 1
                return httpx.Response(200, json={
                    "access_token": f"access-r{self.refresh_counter}",
                    "refresh_token": f"refresh-r{self.refresh_counter}",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": self.scope,
                })
        return httpx.Response(404, json={"error": "not found"})


class MemoryStore:
    backend_name = "memory-test"

    def __init__(self):
        self.token = None

    def get_refresh_token(self):
        return self.token

    def set_refresh_token(self, token):
        self.token = token

    def clear_refresh_token(self):
        self.token = None


def install(monkeypatch, tmp_path, fake: FakeOpenAI) -> MemoryStore:
    """Point chatgpt_auth at the fake server, a temp data dir and a memory store."""
    import asyncio

    store = MemoryStore()
    chatgpt_auth._token_store.set_override(store)
    monkeypatch.setattr(chatgpt_auth.app_dirs, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(chatgpt_auth, "_transport", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(chatgpt_auth, "_access_token", None)
    monkeypatch.setattr(chatgpt_auth, "_access_expires_at", 0.0)
    monkeypatch.setattr(chatgpt_auth, "_active", None)
    monkeypatch.setattr(chatgpt_auth, "_refresh_lock", asyncio.Lock())
    return store


def callback_url(sign_in: chatgpt_auth.SignIn, **params: str) -> str:
    from urllib.parse import urlencode

    query = {"code": "auth-code", "state": sign_in.state, "client_id": ISSUED_CLIENT_ID,
             "scope": chatgpt_auth.SCOPES}
    query.update(params)
    query = {k: v for k, v in query.items() if v is not None}
    return f"{sign_in.redirect_uri}?{urlencode(query)}"


def nonce_of(sign_in: chatgpt_auth.SignIn) -> str:
    return parse_qs(sign_in.auth_url.split("?", 1)[1])["nonce"][0]


__all__ = [
    "FakeOpenAI", "MemoryStore", "install", "callback_url", "nonce_of", "id_token",
    "sign_jwt", "other_key", "ISSUED_CLIENT_ID",
]
