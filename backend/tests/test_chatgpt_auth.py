"""ChatGPT plan sign-in (Sign in with ChatGPT for open-source apps).

Everything runs against a fake OpenAI behind ``httpx.MockTransport``. The
desktop listener is exercised over a real loopback socket on 127.0.0.1.
"""
import asyncio
import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import auth_storage
import chatgpt_auth
from tests.helpers import chatgpt_fake
from tests.helpers.chatgpt_fake import ISSUED_CLIENT_ID, FakeOpenAI, callback_url, nonce_of


@pytest.fixture
def fake():
    return FakeOpenAI()


@pytest.fixture
def store(monkeypatch, tmp_path, fake):
    store = chatgpt_fake.install(monkeypatch, tmp_path, fake)
    yield store
    chatgpt_auth._token_store.set_override(None)


def _query(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def _start(fake):
    sign_in = await chatgpt_auth.start_sign_in()
    fake.nonce = nonce_of(sign_in)
    return sign_in


async def _sign_in(fake, **callback):
    sign_in = await _start(fake)
    chatgpt_auth.submit_callback_url(sign_in, callback_url(sign_in, **callback))
    await sign_in.task
    return sign_in


def _signed_in_state(store, *, scopes=None, access_ttl=3600):
    chatgpt_auth.save_account(chatgpt_auth.ChatGPTAccount(
        client_id=ISSUED_CLIENT_ID, subject="user-1", email="someone@example.com",
        plan="Plus", scopes=scopes if scopes is not None else sorted(chatgpt_auth.SCOPES.split()),
    ))
    store.token = "refresh-0"
    if access_ttl:
        chatgpt_auth._access_token = "access-0"
        chatgpt_auth._access_expires_at = time.time() + access_ttl


async def _http_get(url: str) -> tuple[int, str]:
    parts = urlsplit(url)
    reader, writer = await asyncio.open_connection(parts.hostname, parts.port)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    writer.write(f"GET {target} HTTP/1.1\r\nHost: {parts.netloc}\r\n\r\n".encode())
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    head, _, body = data.decode().partition("\r\n\r\n")
    return int(head.split(" ")[1]), body


class TestPkceAndAuthorizeUrl:
    def test_pkce_challenge_is_s256_of_the_verifier(self):
        verifier, challenge = chatgpt_auth.make_pkce()
        assert 43 <= len(verifier) <= 128
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        assert challenge == expected
        assert "=" not in challenge

    async def test_first_sign_in_registers_with_the_dynamic_client(self, store, fake):
        sign_in = await _start(fake)
        q = _query(sign_in.auth_url)
        assert sign_in.auth_url.startswith(chatgpt_auth.AUTHORIZE_URL + "?")
        assert q["client_id"] == "dynamic_agent_client"
        assert q["agent_name_hint"] == "Stimma"
        assert q["ext_agent_host_id"].startswith("urn:uuid:")
        assert q["scope"] == "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
        assert q["resource"] == "https://api.openai.com/v1"
        assert q["response_type"] == "code"
        assert q["code_challenge_method"] == "S256"
        assert q["state"] == sign_in.state and len(q["state"]) >= 32
        assert q["nonce"]
        redirect = urlsplit(q["redirect_uri"])
        assert redirect.scheme == "http" and redirect.hostname == "127.0.0.1"
        assert redirect.path == "/auth/callback" and redirect.port
        assert "prompt" not in q and "login_hint" not in q
        await chatgpt_auth.cancel_sign_in(sign_in)

    async def test_each_attempt_gets_fresh_state_nonce_and_verifier(self, store, fake):
        first = await _start(fake)
        second = await _start(fake)
        assert first.cancelled
        assert first.state != second.state
        assert first.nonce != second.nonce
        assert first.verifier != second.verifier
        await chatgpt_auth.cancel_sign_in(second)

    async def test_returning_sign_in_reuses_the_issued_client(self, store, fake):
        registration = chatgpt_auth.load_registration()
        registration.client_id = ISSUED_CLIENT_ID
        registration.email = "someone@example.com"
        chatgpt_auth.save_registration(registration)
        sign_in = await _start(fake)
        q = _query(sign_in.auth_url)
        assert q["client_id"] == ISSUED_CLIENT_ID
        assert "agent_name_hint" not in q
        assert q["login_hint"] == "someone@example.com"
        assert q["ext_agent_host_id"] == registration.host_id
        assert "prompt" not in q
        await chatgpt_auth.cancel_sign_in(sign_in)

    async def test_declined_plan_use_asks_for_consent_next_time(self, store, fake):
        registration = chatgpt_auth.load_registration()
        registration.client_id = ISSUED_CLIENT_ID
        registration.plan_enabled = False
        chatgpt_auth.save_registration(registration)
        sign_in = await _start(fake)
        assert _query(sign_in.auth_url)["prompt"] == "consent"
        await chatgpt_auth.cancel_sign_in(sign_in)

    def test_host_id_is_stable(self, store):
        first = chatgpt_auth.load_registration().host_id
        assert chatgpt_auth.load_registration().host_id == first


class TestCallbackParsing:
    REDIRECT = "http://127.0.0.1:51234/auth/callback"

    def parse(self, text, state="s" * 40):
        return chatgpt_auth.parse_callback_url(text, redirect_uri=self.REDIRECT, state=state)

    def test_full_address(self):
        params = self.parse(f"{self.REDIRECT}?code=c1&state={'s' * 40}&client_id=oaiapp_x")
        assert params == {"code": "c1", "state": "s" * 40, "client_id": "oaiapp_x"}

    def test_address_pasted_without_scheme_and_with_spaces(self):
        params = self.parse(f"  127.0.0.1:51234/auth/callback?code=c1&state={'s' * 40}\n")
        assert params["code"] == "c1"

    def test_localhost_spelling_is_accepted(self):
        assert self.parse(f"http://localhost:51234/auth/callback?code=c&state={'s' * 40}")

    @pytest.mark.parametrize("text", [
        "",
        "not a url at all",
        "http://127.0.0.1:51234/auth/callback?code=c&state=wrong",
        "http://127.0.0.1:51234/callback?code=c&state=" + "s" * 40,
        "http://127.0.0.1:9999/auth/callback?code=c&state=" + "s" * 40,
        "https://127.0.0.1:51234/auth/callback?code=c&state=" + "s" * 40,
        "http://evil.example/auth/callback?code=c&state=" + "s" * 40,
        "http://127.0.0.1:51234/auth/callback?code=c&code=d&state=" + "s" * 40,
    ])
    def test_foreign_addresses_are_rejected(self, text):
        with pytest.raises(chatgpt_auth.ChatGPTAuthError) as exc:
            self.parse(text)
        assert exc.value.code == "wrong_address"


class TestDesktopListener:
    async def test_browser_return_completes_sign_in(self, store, fake):
        sign_in = await _start(fake)
        status, body = await _http_get(callback_url(sign_in))
        assert status == 200
        assert "signed in" in body
        await sign_in.task

        account = chatgpt_auth.load_account()
        assert account.email == "someone@example.com"
        assert account.plan == "Plus"
        assert account.client_id == ISSUED_CLIENT_ID
        assert store.token == "refresh-1"
        assert chatgpt_auth.is_signed_in()
        assert chatgpt_auth.load_registration().client_id == ISSUED_CLIENT_ID
        # The exchange used the issued client, the same redirect and the verifier.
        exchange = fake.calls("/oauth/token")[0]
        assert exchange["client_id"] == ISSUED_CLIENT_ID
        assert exchange["redirect_uri"] == sign_in.redirect_uri
        assert exchange["code_verifier"] == sign_in.verifier
        assert exchange["resource"] == "https://api.openai.com/v1"
        # Tokens never reach the non-secret state file.
        saved = (chatgpt_auth.app_dirs.get_data_dir() / chatgpt_auth.STATE_FILENAME).read_text()
        assert "refresh-1" not in saved and "access-1" not in saved
        # The listener is gone once the sign-in ends.
        with pytest.raises(OSError):
            await _http_get(callback_url(sign_in))

    async def test_stray_request_does_not_end_the_sign_in(self, store, fake):
        sign_in = await _start(fake)
        status, _ = await _http_get(callback_url(sign_in, state="forged"))
        assert status == 400
        status, _ = await _http_get(sign_in.redirect_uri.replace("/auth/callback", "/favicon.ico"))
        assert status == 404
        assert not sign_in.done
        status, _ = await _http_get(callback_url(sign_in))
        assert status == 200
        await sign_in.task
        assert sign_in.account is not None


class TestPastedAddress:
    async def test_pasted_address_completes_sign_in(self, store, fake):
        sign_in = await _sign_in(fake)
        assert sign_in.account is not None and sign_in.error is None
        assert chatgpt_auth.is_signed_in()

    async def test_wrong_paste_keeps_waiting(self, store, fake):
        sign_in = await _start(fake)
        with pytest.raises(chatgpt_auth.ChatGPTAuthError):
            chatgpt_auth.submit_callback_url(sign_in, "http://127.0.0.1:1/auth/callback?code=x&state=y")
        assert not sign_in.done
        chatgpt_auth.submit_callback_url(sign_in, callback_url(sign_in))
        await sign_in.task
        assert sign_in.account is not None


class TestSignInFailures:
    async def test_declined_consent(self, store, fake):
        sign_in = await _sign_in(fake, code=None, error="access_denied")
        assert sign_in.error.code == "declined"
        assert not fake.calls("/oauth/token")

    async def test_registration_without_issued_client_is_incomplete(self, store, fake):
        sign_in = await _sign_in(fake, client_id=None)
        assert sign_in.error.code == "sign_in_failed"
        assert not fake.calls("/oauth/token")

    async def test_dynamic_client_id_is_never_used_for_exchange(self, store, fake):
        sign_in = await _sign_in(fake, client_id="dynamic_agent_client")
        assert sign_in.error.code == "sign_in_failed"

    async def test_returning_sign_in_rejects_a_different_client(self, store, fake):
        registration = chatgpt_auth.load_registration()
        registration.client_id = ISSUED_CLIENT_ID
        chatgpt_auth.save_registration(registration)
        sign_in = await _sign_in(fake, client_id="oaiapp_someone_else")
        assert sign_in.error.code == "sign_in_failed"
        assert chatgpt_auth.load_registration().client_id == ISSUED_CLIENT_ID

    async def test_nonce_mismatch_fails_verification(self, store, fake):
        sign_in = await _start(fake)
        fake.nonce = "not-the-nonce"
        chatgpt_auth.submit_callback_url(sign_in, callback_url(sign_in))
        await sign_in.task
        assert sign_in.error.code == "sign_in_failed"
        assert store.token is None

    async def test_wrong_audience_fails_verification(self, store, fake):
        fake.client_id = "oaiapp_other"
        sign_in = await _sign_in(fake)
        assert sign_in.error.code == "sign_in_failed"
        assert store.token is None

    async def test_bad_signature_fails_verification(self, store, fake, monkeypatch):
        real = chatgpt_fake.id_token

        def forged(**kwargs):
            token = real(**kwargs)
            header, payload, _ = token.split(".")
            other = chatgpt_fake.sign_jwt(json.loads(base64.urlsafe_b64decode(payload + "==")),
                                          key=chatgpt_fake.other_key())
            return f"{header}.{payload}.{other.split('.')[2]}"

        monkeypatch.setattr(chatgpt_fake, "id_token", forged)
        sign_in = await _sign_in(fake)
        assert sign_in.error.code == "sign_in_failed"

    async def test_missing_plan_scope_is_not_saved(self, store, fake):
        fake.scope = "openid profile email offline_access"
        sign_in = await _sign_in(fake)
        assert sign_in.error.code == "plan_not_enabled"
        assert store.token is None
        assert not chatgpt_auth.is_signed_in()
        registration = chatgpt_auth.load_registration()
        assert registration.client_id == ISSUED_CLIENT_ID
        assert registration.plan_enabled is False
        # The useless grant is revoked rather than left behind.
        assert fake.calls("/oauth/revoke")[0]["token"] == "refresh-1"

    async def test_ineligible_account_is_refused(self, store, fake):
        fake.models_status = 403
        fake.models_body = {"error": {"code": "subscription_sharing_user_not_eligible",
                                      "message": "not eligible"}}
        sign_in = await _sign_in(fake)
        assert sign_in.error.code == "plan_not_supported"
        assert sign_in.error.message == (
            "OpenAI doesn't allow this ChatGPT plan to be used in other apps."
        )
        assert store.token is None
        assert chatgpt_auth.load_account() is None

    @pytest.mark.parametrize("plan, label", [
        ("go", "Go"), ("business", "Business"), ("team", "Business"),
        ("free", "Free"), ("pro", "Pro"),
    ])
    async def test_any_plan_connects_when_openai_allows_it(self, store, fake, plan, label):
        # Stimma doesn't gate plans; OpenAI's model list is the only check.
        fake.plan = plan
        sign_in = await _sign_in(fake)
        assert sign_in.error is None
        assert fake.calls("/v1/models")
        assert chatgpt_auth.load_account().plan == label
        assert store.token == "refresh-1"

    async def test_expired_code(self, store, fake):
        async def handler(request):
            if str(request.url) == chatgpt_auth.TOKEN_URL:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return await fake.handler(request)

        chatgpt_auth._transport = httpx.MockTransport(handler)
        sign_in = await _sign_in(fake)
        assert sign_in.error.code == "sign_in_expired"

    async def test_a_different_account_resets_the_registration(self, store, fake):
        registration = chatgpt_auth.load_registration()
        registration.client_id = ISSUED_CLIENT_ID
        registration.subject = "user-0"
        chatgpt_auth.save_registration(registration)
        sign_in = await _sign_in(fake)
        assert sign_in.error.code == "different_account"
        assert chatgpt_auth.load_registration().client_id is None

    async def test_cancel_closes_the_listener(self, store, fake):
        sign_in = await _start(fake)
        await chatgpt_auth.cancel_sign_in(sign_in)
        assert sign_in.cancelled
        with pytest.raises(OSError):
            await _http_get(callback_url(sign_in))


class TestRefresh:
    async def test_fresh_token_needs_no_refresh(self, store, fake):
        _signed_in_state(store)
        assert await chatgpt_auth.get_access_token() == "access-0"
        assert not fake.calls("/oauth/token")

    async def test_concurrent_callers_share_one_refresh(self, store, fake):
        _signed_in_state(store, access_ttl=0)
        fake.refresh_delay = 0.05
        tokens = await asyncio.gather(*(chatgpt_auth.get_access_token() for _ in range(6)))
        assert set(tokens) == {"access-r1"}
        refreshes = fake.calls("/oauth/token")
        assert len(refreshes) == 1
        assert refreshes[0] == {
            "grant_type": "refresh_token", "client_id": ISSUED_CLIENT_ID,
            "refresh_token": "refresh-0", "resource": "https://api.openai.com/v1",
        }
        # The rotated refresh token replaces the old one.
        assert store.token == "refresh-r1"

    async def test_forced_refreshes_serialize(self, store, fake):
        _signed_in_state(store)
        fake.refresh_delay = 0.02
        await asyncio.gather(*(chatgpt_auth.get_access_token(force_refresh=True) for _ in range(3)))
        sent = [form["refresh_token"] for form in fake.calls("/oauth/token")]
        # Each refresh used the token the previous one returned; none raced.
        assert sent == ["refresh-0"]

    async def test_dead_refresh_token_signs_out_but_keeps_registration(self, store, fake):
        _signed_in_state(store, access_ttl=0)
        chatgpt_auth.save_registration(chatgpt_auth.Registration(
            host_id="urn:uuid:test", client_id=ISSUED_CLIENT_ID, subject="user-1"))
        fake.refresh_response = lambda form: httpx.Response(400, json={"error": "refresh_token_reused"})
        with pytest.raises(chatgpt_auth.ChatGPTAuthError) as exc:
            await chatgpt_auth.get_access_token()
        assert exc.value.code == "chatgpt_not_signed_in"
        assert exc.value.relogin_required
        assert store.token is None
        assert chatgpt_auth.load_account() is None
        assert chatgpt_auth.load_registration().client_id == ISSUED_CLIENT_ID

    async def test_invalid_client_forgets_the_registration(self, store, fake):
        _signed_in_state(store, access_ttl=0)
        chatgpt_auth.save_registration(chatgpt_auth.Registration(
            host_id="urn:uuid:test", client_id=ISSUED_CLIENT_ID))
        fake.refresh_response = lambda form: httpx.Response(401, json={"error": "invalid_client"})
        with pytest.raises(chatgpt_auth.ChatGPTAuthError):
            await chatgpt_auth.get_access_token()
        registration = chatgpt_auth.load_registration()
        assert registration.client_id is None
        assert registration.host_id == "urn:uuid:test"

    async def test_server_trouble_keeps_the_session(self, store, fake):
        _signed_in_state(store, access_ttl=0)
        fake.refresh_response = lambda form: httpx.Response(502, text="bad gateway")
        with pytest.raises(chatgpt_auth.ChatGPTAuthError) as exc:
            await chatgpt_auth.get_access_token()
        assert exc.value.code == "chatgpt_network_error"
        assert store.token == "refresh-0"
        assert chatgpt_auth.load_account() is not None

    async def test_plan_scope_is_required_before_inference(self, store, fake):
        _signed_in_state(store, scopes=["email", "openid", "profile"])
        with pytest.raises(chatgpt_auth.ChatGPTAuthError) as exc:
            await chatgpt_auth.get_access_token()
        assert exc.value.code == "chatgpt_not_signed_in"
        assert not chatgpt_auth.is_signed_in()

    async def test_signed_out(self, store, fake):
        with pytest.raises(chatgpt_auth.ChatGPTAuthError) as exc:
            await chatgpt_auth.get_access_token()
        assert exc.value.code == "chatgpt_not_signed_in"


class TestEarlierSignIn:
    def _legacy(self, store):
        path = chatgpt_auth.app_dirs.get_data_dir() / chatgpt_auth.STATE_FILENAME
        path.write_text(json.dumps({"account_id": "acct", "email": "a@b.test", "plan": "plus"}))
        store.token = "old-device-code-refresh-token"
        return path

    async def test_device_code_session_reads_as_signed_out(self, store):
        self._legacy(store)
        assert chatgpt_auth.load_account() is None
        assert not chatgpt_auth.is_signed_in()
        with pytest.raises(chatgpt_auth.ChatGPTAuthError) as exc:
            await chatgpt_auth.get_access_token()
        assert exc.value.code == "chatgpt_not_signed_in"

    async def test_reading_never_deletes_anything(self, store):
        path = self._legacy(store)
        chatgpt_auth.load_account()
        chatgpt_auth.is_signed_in()
        assert path.exists()
        assert store.token == "old-device-code-refresh-token"

    async def test_new_sign_in_replaces_the_old_session(self, store, fake):
        self._legacy(store)
        await _sign_in(fake)
        assert store.token == "refresh-1"
        assert chatgpt_auth.load_account().client_id == ISSUED_CLIENT_ID

    async def test_sign_out_clears_the_old_session(self, store, fake):
        path = self._legacy(store)
        assert await chatgpt_auth.sign_out() is True
        assert store.token is None
        assert not path.exists()
        assert not fake.calls("/oauth/revoke")

    def test_unreadable_state_reads_as_signed_out(self, store):
        (chatgpt_auth.app_dirs.get_data_dir() / chatgpt_auth.STATE_FILENAME).write_text("{not json")
        assert chatgpt_auth.load_account() is None


class TestSignOut:
    async def test_sign_out_revokes_then_clears(self, store, fake):
        _signed_in_state(store)
        host_id = chatgpt_auth.load_registration().host_id
        assert await chatgpt_auth.sign_out() is True
        revoke = fake.calls("/oauth/revoke")[0]
        assert revoke == {"token": "refresh-0", "token_type_hint": "refresh_token",
                          "client_id": ISSUED_CLIENT_ID}
        assert store.token is None
        assert chatgpt_auth.load_account() is None
        assert chatgpt_auth._access_token is None
        assert chatgpt_auth.load_registration().host_id == host_id

    async def test_unconfirmed_revoke_still_clears_locally(self, store, fake, monkeypatch):
        _signed_in_state(store)
        fake.revoke_status = 503
        monkeypatch.setattr(chatgpt_auth.asyncio, "sleep", _no_sleep)
        assert await chatgpt_auth.sign_out() is False
        assert len(fake.calls("/oauth/revoke")) == 3
        assert store.token is None


async def _no_sleep(_seconds):
    return None


class TestModels:
    async def test_only_listed_models_in_server_order(self, store, fake):
        models = await chatgpt_auth.fetch_models("access")
        assert [m["id"] for m in models] == [
            "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna",
            "gpt-5.5", "gpt-5.3-codex-spark",
        ]
        assert models[0]["name"] == "GPT-6.2 Sol"

    def test_newest_per_series(self):
        entries = [{"id": i} for i in (
            "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.10-luna", "gpt-6.9-luna",
            "gpt-6.2-astra", "gpt-5.5", "gpt-5.4-mini", "gpt-6.2-sol-mini",
        )]
        assert [e["id"] for e in chatgpt_auth.newest_per_series(entries)] == [
            "gpt-6.2-sol", "gpt-6.10-luna", "gpt-6.2-astra",
        ]

    async def test_reasoning_levels_are_read_in_either_shape(self, store, fake):
        fake.models_body = {"models": [
            {"slug": "gpt-6-luna", "display_name": "Luna", "visibility": "list",
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
             "default_reasoning_level": "low"},
            {"slug": "gpt-6.2-sol", "display_name": "Sol", "visibility": "list",
             "supported_reasoning_efforts": ["medium"]},
        ]}
        models = await chatgpt_auth.fetch_models("access")
        assert models[0]["reasoning_efforts"] == ["low", "high"]
        assert models[0]["default_reasoning_effort"] == "low"
        assert models[1]["reasoning_efforts"] == ["medium"]

    async def test_list_sends_the_access_token(self, store, fake):
        seen = {}

        async def handler(request):
            seen["auth"] = request.headers.get("authorization")
            return await fake.handler(request)

        chatgpt_auth._transport = httpx.MockTransport(handler)
        await chatgpt_auth.fetch_models("access-xyz")
        assert seen["auth"] == "Bearer access-xyz"


class TestUsageLimit:
    def test_limit_is_remembered_until_a_success(self, store):
        _signed_in_state(store)
        chatgpt_auth.note_usage_limit()
        assert chatgpt_auth.current_limit(chatgpt_auth.load_account())["resets_at"] is None
        chatgpt_auth.clear_usage_limit()
        assert chatgpt_auth.current_limit(chatgpt_auth.load_account()) is None

    def test_limit_with_a_past_reset_has_lifted(self, store):
        _signed_in_state(store)
        chatgpt_auth.note_usage_limit(resets_at="2000-01-01T00:00:00+00:00")
        assert chatgpt_auth.current_limit(chatgpt_auth.load_account()) is None


class TestCredentialIsolation:
    def test_chatgpt_and_cloud_use_distinct_credential_keys(self):
        """Signing out of one must never disturb the other."""
        cloud = auth_storage.CLOUD_CREDENTIAL_KEY
        chatgpt = auth_storage.CHATGPT_CREDENTIAL_KEY
        assert cloud.account_kind != chatgpt.account_kind
        assert cloud.keychain_service != chatgpt.keychain_service
        assert cloud.windows_target != chatgpt.windows_target
        assert cloud.fallback_filename != chatgpt.fallback_filename

    def test_cloud_credential_names_are_unchanged(self):
        """These names key credentials already written by shipped builds."""
        cloud = auth_storage.CLOUD_CREDENTIAL_KEY
        assert cloud.keychain_service == "Stimma Cloud Auth"
        assert cloud.account_kind == "stimma-cloud-refresh-token"
        assert cloud.windows_target == "Stimma Cloud:{bundle}:{sandbox}:refresh-token"
        assert cloud.fallback_filename == "cloud_auth_tokens.json"
