"""ChatGPT-plan sign-in: OpenAI's "Sign in with ChatGPT" for open-source apps.

The flow (OAuth 2.0 authorization code + PKCE, OpenID Connect):

1. The first sign-in registers Stimma in the user's ChatGPT account. It sends
   ``client_id=dynamic_agent_client`` with ``agent_name_hint=Stimma`` and this
   install's ``ext_agent_host_id``. The callback returns an issued
   ``oaiapp_...`` client ID, saved and reused for every later sign-in.
2. The browser returns to a loopback callback on ``127.0.0.1``. On the desktop a
   short-lived listener catches it. When the browser runs on another device
   (a headless server), that redirect lands on a dead page and the user pastes
   its address into Stimma instead; both paths end in the same exchange.
3. The code is exchanged for tokens, the ID token is verified against OpenAI's
   published keys, and the granted scopes must include
   ``chatgpt.tokens.use.direct`` before any inference.

Boundaries this module keeps:

* The refresh token lives in the OS credential store (``auth_storage``), never
  in ``config.yaml`` and never in an API response. Access tokens live in
  memory only and are re-minted from the refresh token after a restart.
* Refresh tokens rotate on every refresh, so refreshes are serialized.
* Signing out revokes the refresh token at OpenAI before clearing it locally,
  and keeps the client registration and host ID for the next sign-in.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

import app_dirs
from auth_storage import CHATGPT_CREDENTIAL_KEY, SecretTokenStore
from core.logging import get_logger

log = get_logger(__name__)

# --- OpenAI endpoints -------------------------------------------------------

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"

API_BASE_URL = "https://api.openai.com/v1"
RESOURCE = API_BASE_URL
RESPONSES_URL = f"{API_BASE_URL}/responses"
MODELS_URL = f"{API_BASE_URL}/models"
MANAGE_USAGE_URL = "https://chatgpt.com/settings/usage"

DYNAMIC_CLIENT_ID = "dynamic_agent_client"
AGENT_NAME = "Stimma"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PATH = "/auth/callback"

USER_AGENT = "Stimma"

# Refresh this far ahead of expiry so an in-flight turn never races the clock.
REFRESH_SKEW_SECONDS = 120
# How long one sign-in attempt waits for the browser to come back.
SIGN_IN_TIMEOUT_SECONDS = 15 * 60
# Plans that may use the ChatGPT plan from an open-source app.
ELIGIBLE_PLANS = {"plus", "pro"}

STATE_FILENAME = "chatgpt_auth.json"
REGISTRATION_FILENAME = "chatgpt_registration.json"
STATE_VERSION = 2

# Refresh-token errors that mean the session is gone for good.
_DEAD_REFRESH_CODES = {
    "invalid_grant",
    "invalid_refresh_token",
    "token_expired",
    "refresh_token_expired",
    "refresh_token_invalidated",
    "refresh_token_reused",
}

# Tests swap in an ``httpx.MockTransport``; production uses the network.
_transport: Optional[httpx.AsyncBaseTransport] = None


def _client(timeout: float = 20.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout), transport=_transport)


def _headers(**extra: str) -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "application/json", **extra}


# --- errors -----------------------------------------------------------------


class ChatGPTAuthError(Exception):
    """A typed ChatGPT-plan auth failure.

    ``code`` is a stable machine string. Runtime failures use the
    ``chatgpt_*`` codes the chat error UI already knows; sign-in failures use
    the short session codes the connection UI switches on.
    ``relogin_required`` separates "your session is gone" from "try later".
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        relogin_required: bool = False,
        retry_after: Optional[int] = None,
        oauth_error: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.relogin_required = relogin_required
        self.retry_after = retry_after
        self.oauth_error = oauth_error  # the token endpoint's own error code


def _not_signed_in(message: str = "Sign in to ChatGPT again in Settings.") -> ChatGPTAuthError:
    return ChatGPTAuthError(message, code="chatgpt_not_signed_in", relogin_required=True)


# --- persisted state --------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_json(name: str) -> Optional[dict[str, Any]]:
    path = app_dirs.get_data_dir() / name
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        log.warning("ChatGPT state file is unreadable; ignoring it", file=name)
        return None
    return data if isinstance(data, dict) else None


def _write_json(name: str, data: dict[str, Any]) -> None:
    from auth_storage import _write_auth_state_json

    _write_auth_state_json(app_dirs.get_data_dir() / name, data)  # type: ignore[arg-type]


def _remove(name: str) -> None:
    try:
        (app_dirs.get_data_dir() / name).unlink(missing_ok=True)
    except OSError as e:
        log.warning("could not remove ChatGPT state file", file=name, reason=str(e))


@dataclass
class Registration:
    """This install's identity with OpenAI. Survives sign-out.

    ``host_id`` names this install; ``client_id`` is the agent registration
    the user approved in ChatGPT. Neither is a credential.
    """

    host_id: str
    client_id: Optional[str] = None
    subject: Optional[str] = None
    email: Optional[str] = None
    # False after a sign-in that came back without plan permission, so the
    # next attempt asks for consent again.
    plan_enabled: Optional[bool] = None


def load_registration() -> Registration:
    """Return this install's registration, creating the host ID on first use."""
    data = _read_json(REGISTRATION_FILENAME) or {}
    host_id = data.get("host_id")
    if not isinstance(host_id, str) or not host_id.startswith("urn:uuid:"):
        registration = Registration(host_id=f"urn:uuid:{uuid.uuid4()}")
        save_registration(registration)
        return registration
    client_id = data.get("client_id")
    return Registration(
        host_id=host_id,
        client_id=client_id if isinstance(client_id, str) and client_id.startswith("oaiapp_") else None,
        subject=data.get("subject") if isinstance(data.get("subject"), str) else None,
        email=data.get("email") if isinstance(data.get("email"), str) else None,
        plan_enabled=data.get("plan_enabled") if isinstance(data.get("plan_enabled"), bool) else None,
    )


def save_registration(registration: Registration) -> None:
    _write_json(REGISTRATION_FILENAME, {
        "host_id": registration.host_id,
        "client_id": registration.client_id,
        "subject": registration.subject,
        "email": registration.email,
        "plan_enabled": registration.plan_enabled,
    })


@dataclass
class ChatGPTAccount:
    """Non-secret state of the signed-in account, safe to persist."""

    client_id: str
    subject: str
    email: Optional[str] = None
    plan: Optional[str] = None  # display form: "Plus", "Pro"
    scopes: list[str] = field(default_factory=list)
    connected_at: Optional[str] = None
    last_refresh: Optional[str] = None
    # Set when OpenAI last refused a request for a usage limit.
    limit: Optional[dict[str, Any]] = None
    models: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "client_id": self.client_id,
            "subject": self.subject,
            "email": self.email,
            "plan": self.plan,
            "scopes": self.scopes,
            "connected_at": self.connected_at,
            "last_refresh": self.last_refresh,
            "limit": self.limit,
            "models": self.models,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Optional["ChatGPTAccount"]:
        client_id, subject = data.get("client_id"), data.get("subject")
        if not isinstance(client_id, str) or not isinstance(subject, str):
            return None
        scopes = data.get("scopes")
        limit = data.get("limit")
        models = data.get("models")
        return cls(
            client_id=client_id,
            subject=subject,
            email=data.get("email"),
            plan=data.get("plan"),
            scopes=[s for s in scopes if isinstance(s, str)] if isinstance(scopes, list) else [],
            connected_at=data.get("connected_at"),
            last_refresh=data.get("last_refresh"),
            limit=limit if isinstance(limit, dict) else None,
            models=[m for m in models if isinstance(m, dict)] if isinstance(models, list) else [],
        )


_token_store = SecretTokenStore(CHATGPT_CREDENTIAL_KEY, description="ChatGPT refresh token")

_access_token: Optional[str] = None
_access_expires_at: float = 0.0
_refresh_lock = asyncio.Lock()


def load_account() -> Optional[ChatGPTAccount]:
    """The signed-in account, or None when signed out. Never writes.

    A session saved by the earlier device-code sign-in has no issued client
    ID and cannot be refreshed here, so it reads as signed out. Its leftovers
    are replaced by the next sign-in, or cleared by signing out.
    """
    data = _read_json(STATE_FILENAME)
    if data is None or data.get("version") != STATE_VERSION:
        return None
    return ChatGPTAccount.from_json(data)


def save_account(account: ChatGPTAccount) -> None:
    _write_json(STATE_FILENAME, account.to_json())


def is_signed_in() -> bool:
    account = load_account()
    return account is not None and PLAN_SCOPE in account.scopes and bool(_token_store.get())


def _clear_session() -> None:
    """Forget tokens and account state; keep the registration and host ID."""
    global _access_token, _access_expires_at
    _access_token, _access_expires_at = None, 0.0
    _token_store.clear()
    _remove(STATE_FILENAME)


# --- usage-limit memory -----------------------------------------------------


def note_usage_limit(*, resets_at: Optional[str] = None) -> None:
    """Remember that OpenAI refused a request for a usage limit."""
    account = load_account()
    if account is None:
        return
    account.limit = {"seen_at": _now_iso(), "resets_at": resets_at}
    save_account(account)


def clear_usage_limit() -> None:
    """A request went through, so no limit is in force any more."""
    account = load_account()
    if account is None or account.limit is None:
        return
    account.limit = None
    save_account(account)


def current_limit(account: Optional[ChatGPTAccount]) -> Optional[dict[str, Any]]:
    """The remembered limit, unless its reset time has passed."""
    if account is None or not account.limit:
        return None
    resets_at = account.limit.get("resets_at")
    if isinstance(resets_at, str):
        try:
            when = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
            if when <= datetime.now(timezone.utc):
                return None
        except ValueError:
            pass
    return account.limit


# --- JWT helpers ------------------------------------------------------------


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def decode_jwt_claims(token: Optional[str]) -> dict[str, Any]:
    """Best-effort decode of a JWT payload without verification. {} on failure."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        claims = json.loads(_b64url_decode(token.split(".")[1]))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def plan_from_claims(claims: dict[str, Any]) -> Optional[str]:
    """The raw ChatGPT plan type, when the ID token carries one."""
    auth = claims.get("https://api.openai.com/auth")
    value = auth.get("chatgpt_plan_type") if isinstance(auth, dict) else None
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def plan_label(plan: Optional[str]) -> Optional[str]:
    if not plan:
        return None
    return {"plus": "Plus", "pro": "Pro"}.get(plan, plan.replace("_", " ").title())


async def _fetch_jwks() -> dict[str, Any]:
    async with _client(10.0) as client:
        response = await client.get(JWKS_URL, headers=_headers())
    if response.status_code != 200:
        raise ValueError(f"key set HTTP {response.status_code}")
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise ValueError("key set is malformed")
    return data


def _rsa_key(jwk: dict[str, Any]):
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers

    n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
    e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
    return RSAPublicNumbers(e, n).public_key()


async def verify_id_token(id_token: str, *, client_id: str, nonce: str) -> dict[str, Any]:
    """Verify an RS256 ID token against OpenAI's key set and return its claims.

    Checks signature, issuer, audience (the issued client ID), expiry, and the
    nonce sent with this sign-in attempt. Raises ``ValueError`` on any failure.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    parts = id_token.split(".")
    if len(parts) != 3:
        raise ValueError("not a JWT")
    header = json.loads(_b64url_decode(parts[0]))
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str) or not header["kid"]:
        raise ValueError("unexpected signing header")
    jwks = await _fetch_jwks()
    jwk = next(
        (k for k in jwks["keys"] if isinstance(k, dict) and k.get("kid") == header["kid"] and k.get("kty") == "RSA"),
        None,
    )
    if jwk is None:
        raise ValueError("unknown signing key")
    try:
        _rsa_key(jwk).verify(
            _b64url_decode(parts[2]),
            f"{parts[0]}.{parts[1]}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as e:
        raise ValueError("bad signature") from e

    claims = json.loads(_b64url_decode(parts[1]))
    if not isinstance(claims, dict):
        raise ValueError("claims are malformed")
    if claims.get("iss") != ISSUER:
        raise ValueError("wrong issuer")
    audience = claims.get("aud")
    if client_id not in (audience if isinstance(audience, list) else [audience]):
        raise ValueError("wrong audience")
    now = time.time()
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or exp < now - 5:
        raise ValueError("expired")
    if not isinstance(iat, (int, float)):
        raise ValueError("no issue time")
    claim_nonce = claims.get("nonce")
    if not isinstance(claim_nonce, str) or not secrets.compare_digest(claim_nonce.encode(), nonce.encode()):
        raise ValueError("nonce mismatch")
    if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
        raise ValueError("no subject")
    return claims


# --- PKCE and the authorization request ------------------------------------


def make_pkce() -> tuple[str, str]:
    """Return (verifier, S256 challenge)."""
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def build_authorize_url(
    *,
    registration: Registration,
    redirect_uri: str,
    state: str,
    nonce: str,
    code_challenge: str,
) -> str:
    params: dict[str, str] = {
        "client_id": registration.client_id or DYNAMIC_CLIENT_ID,
        "ext_agent_host_id": registration.host_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "resource": RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
    }
    if registration.client_id:
        # Returning sign-in: the registration already exists, so no name hint.
        if registration.email:
            params["login_hint"] = registration.email
        if registration.plan_enabled is False:
            # The last sign-in declined plan use; ask again.
            params["prompt"] = "consent"
    else:
        params["agent_name_hint"] = AGENT_NAME
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# --- sign-in ----------------------------------------------------------------


@dataclass
class SignIn:
    """One sign-in attempt, from opening the browser to saved tokens."""

    id: str
    state: str
    nonce: str
    verifier: str
    redirect_uri: str
    auth_url: str
    registration: Registration
    callback: asyncio.Future
    server: Optional[asyncio.AbstractServer] = None
    task: Optional[asyncio.Task] = None
    account: Optional[ChatGPTAccount] = None
    error: Optional[ChatGPTAuthError] = None
    cancelled: bool = False

    @property
    def done(self) -> bool:
        return self.task is not None and self.task.done()


_active: Optional[SignIn] = None


def get_sign_in(sign_in_id: str) -> Optional[SignIn]:
    return _active if _active is not None and _active.id == sign_in_id else None


async def start_sign_in() -> SignIn:
    """Open a sign-in attempt and listen for the browser's return.

    Always starts the loopback listener: on the desktop it completes the
    sign-in; on a headless server it is harmless, and the user pastes the
    address of the page they land on instead (``submit_callback_url``).
    Starting a new attempt cancels any earlier one.
    """
    global _active
    if _active is not None:
        await cancel_sign_in(_active)

    registration = load_registration()
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    loop = asyncio.get_running_loop()
    holder: dict[str, SignIn] = {}

    async def _on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sign_in = holder.get("sign_in")
        if sign_in is not None:
            await _serve_callback(sign_in, reader, writer)

    try:
        server = await asyncio.start_server(_on_connection, CALLBACK_HOST, 0)
        port = server.sockets[0].getsockname()[1]
    except OSError as e:
        raise ChatGPTAuthError(
            "Couldn't start sign-in. Try again.", code="sign_in_failed"
        ) from e

    redirect_uri = f"http://{CALLBACK_HOST}:{port}{CALLBACK_PATH}"
    sign_in = SignIn(
        id=secrets.token_urlsafe(12),
        state=state,
        nonce=nonce,
        verifier=verifier,
        redirect_uri=redirect_uri,
        auth_url=build_authorize_url(
            registration=registration,
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
            code_challenge=challenge,
        ),
        registration=registration,
        callback=loop.create_future(),
        server=server,
    )
    holder["sign_in"] = sign_in
    sign_in.task = asyncio.create_task(_run_sign_in(sign_in))
    _active = sign_in
    return sign_in


async def cancel_sign_in(sign_in: SignIn) -> None:
    global _active
    sign_in.cancelled = True
    if not sign_in.callback.done():
        sign_in.callback.cancel()
    if sign_in.task is not None and not sign_in.task.done():
        sign_in.task.cancel()
        try:
            await sign_in.task
        except (asyncio.CancelledError, Exception):
            pass
    _close_server(sign_in)
    if _active is sign_in:
        _active = None


def _close_server(sign_in: SignIn) -> None:
    if sign_in.server is not None:
        sign_in.server.close()
        sign_in.server = None


def parse_callback_url(text: str, *, redirect_uri: str, state: str) -> dict[str, str]:
    """Validate a callback address (from the listener or pasted) for this attempt.

    Returns its single-valued query parameters. Raises ``ChatGPTAuthError``
    with code ``wrong_address`` when it isn't this sign-in's callback.
    """
    wrong = ChatGPTAuthError(
        "That address doesn't match this sign-in. Paste the full address of the page you land on.",
        code="wrong_address",
    )
    value = (text or "").strip()
    if not value or len(value) > 16_384:
        raise wrong
    if "://" not in value:
        value = f"http://{value}"
    try:
        url = urlsplit(value)
        expected = urlsplit(redirect_uri)
        port = url.port
    except ValueError as e:
        raise wrong from e
    if (
        url.scheme != "http"
        or url.hostname not in {"127.0.0.1", "localhost"}
        or url.path != expected.path
        or (port is not None and port != expected.port)
    ):
        raise wrong
    query = parse_qs(url.query, keep_blank_values=True)
    if any(len(values) != 1 for values in query.values()):
        raise wrong
    params = {key: values[0] for key, values in query.items()}
    returned_state = params.get("state", "")
    if not secrets.compare_digest(returned_state.encode(), state.encode()):
        raise wrong
    return params


def submit_callback_url(sign_in: SignIn, text: str) -> None:
    """Hand a pasted callback address to the waiting sign-in."""
    params = parse_callback_url(text, redirect_uri=sign_in.redirect_uri, state=sign_in.state)
    if sign_in.callback.done():
        raise ChatGPTAuthError("This sign-in already finished.", code="sign_in_finished")
    sign_in.callback.set_result(params)


async def _serve_callback(
    sign_in: SignIn, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Minimal HTTP handler for the browser's single return to the listener."""
    try:
        try:
            request_line = await asyncio.wait_for(reader.readline(), 10)
            while True:
                line = await asyncio.wait_for(reader.readline(), 10)
                if line in (b"\r\n", b"\n", b""):
                    break
            method, target, _ = request_line.decode("latin-1").split(" ", 2)
        except (asyncio.TimeoutError, ValueError):
            return
        if method != "GET" or urlsplit(target).path != CALLBACK_PATH:
            await _respond(writer, 404, "Not found.")
            return
        if sign_in.callback.done():
            await _respond(writer, 410, "This sign-in is no longer active.")
            return
        try:
            params = parse_callback_url(
                f"http://{CALLBACK_HOST}{target}",
                redirect_uri=f"http://{CALLBACK_HOST}{CALLBACK_PATH}",
                state=sign_in.state,
            )
        except ChatGPTAuthError:
            # A stray request must not end the sign-in; the real one still lands.
            await _respond(writer, 400, "This page doesn't belong to the current sign-in.")
            return
        sign_in.callback.set_result(params)
        if sign_in.task is not None:
            await asyncio.wait({sign_in.task}, timeout=30)
        ok = sign_in.account is not None
        await _respond(
            writer,
            200,
            "You're signed in. You can close this tab and go back to Stimma."
            if ok
            else "Sign-in didn't finish. Go back to Stimma to try again.",
        )
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _respond(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 410: "Gone"}.get(status, "OK")
    body = (
        "<!doctype html><meta charset=utf-8><title>Stimma</title>"
        "<body style=\"font-family:system-ui,sans-serif;display:grid;place-items:center;"
        "min-height:90vh;margin:0\"><p>"
        f"{message}</p></body>"
    ).encode()
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Cache-Control: no-store\r\n"
        "Referrer-Policy: no-referrer\r\n"
        "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode()
    try:
        writer.write(head + body)
        await writer.drain()
    except Exception:
        pass


async def _run_sign_in(sign_in: SignIn) -> None:
    try:
        params = await asyncio.wait_for(asyncio.shield(sign_in.callback), SIGN_IN_TIMEOUT_SECONDS)
        sign_in.account = await _complete_sign_in(sign_in, params)
    except asyncio.TimeoutError:
        sign_in.error = ChatGPTAuthError("Sign-in timed out. Try again.", code="sign_in_expired")
    except asyncio.CancelledError:
        sign_in.cancelled = True
        raise
    except ChatGPTAuthError as e:
        sign_in.error = e
        log.warning("ChatGPT sign-in failed", code=e.code)
    except Exception:
        log.exception("ChatGPT sign-in raised")
        sign_in.error = ChatGPTAuthError("Sign-in didn't finish. Try again.", code="sign_in_failed")
    finally:
        _close_server(sign_in)


async def _complete_sign_in(sign_in: SignIn, params: dict[str, str]) -> ChatGPTAccount:
    """Exchange the code, verify identity and plan permission, and save."""
    registration = sign_in.registration
    error = params.get("error")
    if error:
        if error == "access_denied":
            raise ChatGPTAuthError("Sign-in was canceled in ChatGPT.", code="declined")
        raise ChatGPTAuthError("ChatGPT didn't finish the sign-in. Try again.", code="sign_in_failed")

    code = params.get("code")
    returned_client = params.get("client_id")
    client_id = registration.client_id or returned_client
    if (
        not code
        or not client_id
        or not client_id.startswith("oaiapp_")
        or (registration.client_id and returned_client and returned_client != registration.client_id)
    ):
        raise ChatGPTAuthError("ChatGPT didn't finish the sign-in. Try again.", code="sign_in_failed")

    tokens = await _token_request({
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": sign_in.verifier,
        "redirect_uri": sign_in.redirect_uri,
        "resource": RESOURCE,
    }, during_sign_in=True)

    id_token = tokens.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise ChatGPTAuthError("ChatGPT didn't confirm your account. Try again.", code="sign_in_failed")
    try:
        claims = await verify_id_token(id_token, client_id=client_id, nonce=sign_in.nonce)
    except (ValueError, KeyError, httpx.HTTPError) as e:
        log.warning("ChatGPT ID token failed verification", reason=str(e))
        raise ChatGPTAuthError("ChatGPT didn't confirm your account. Try again.", code="sign_in_failed") from e

    subject = claims["sub"]
    email = claims.get("email") if isinstance(claims.get("email"), str) else None
    if registration.client_id and registration.subject and registration.subject != subject:
        # A registration belongs to one ChatGPT account. Forget it so the next
        # attempt registers the account the user actually chose.
        await _revoke(tokens.get("refresh_token"), client_id)
        registration.client_id = None
        registration.subject = None
        registration.email = None
        registration.plan_enabled = None
        save_registration(registration)
        raise ChatGPTAuthError(
            "That's a different ChatGPT account. Try again to connect it.",
            code="different_account",
        )

    scopes = sorted(set(str(tokens.get("scope") or "").split()))
    registration.client_id = client_id
    registration.subject = subject
    registration.email = email
    registration.plan_enabled = PLAN_SCOPE in scopes
    save_registration(registration)

    if PLAN_SCOPE not in scopes:
        await _revoke(tokens.get("refresh_token"), client_id)
        raise ChatGPTAuthError(
            "Stimma needs permission to use your ChatGPT plan. Sign in again and allow it.",
            code="plan_not_enabled",
        )

    raw_plan = plan_from_claims(claims)
    access_token = str(tokens.get("access_token") or "")
    if raw_plan is not None and raw_plan not in ELIGIBLE_PLANS:
        await _revoke(tokens.get("refresh_token"), client_id)
        raise _plan_not_supported()

    # The live model list doubles as the eligibility check: an ineligible
    # account is refused here before anything is saved.
    models: list[dict[str, Any]] = []
    try:
        models = await fetch_models(access_token)
    except ChatGPTAuthError as e:
        if e.code == "plan_not_supported":
            await _revoke(tokens.get("refresh_token"), client_id)
            raise
        log.warning("ChatGPT model list unavailable after sign-in", code=e.code)

    account = ChatGPTAccount(
        client_id=client_id,
        subject=subject,
        email=email,
        plan=plan_label(raw_plan),
        scopes=scopes,
        connected_at=_now_iso(),
        last_refresh=_now_iso(),
        models=models,
    )
    _store_tokens(tokens)
    save_account(account)
    return account


def _plan_not_supported() -> ChatGPTAuthError:
    return ChatGPTAuthError(
        "This ChatGPT plan isn't supported. Sign in with a Plus or Pro account.",
        code="plan_not_supported",
    )


def _store_tokens(tokens: dict[str, Any]) -> None:
    global _access_token, _access_expires_at
    refresh_token = str(tokens.get("refresh_token") or "").strip()
    if refresh_token:
        _token_store.set(refresh_token)
    _access_token = str(tokens["access_token"]).strip()
    try:
        expires_in = float(tokens.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600.0
    _access_expires_at = time.time() + expires_in


def _oauth_error_code(response: httpx.Response) -> Optional[str]:
    try:
        body = response.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        error = error.get("code") or error.get("type")
    return error.strip() if isinstance(error, str) and error.strip() else None


def _retry_after_seconds(headers: Any) -> Optional[int]:
    try:
        raw = headers.get("Retry-After") if headers is not None else None
        return max(0, int(float(str(raw).strip()))) if raw is not None else None
    except (TypeError, ValueError):
        return None


async def _token_request(form: dict[str, str], *, during_sign_in: bool) -> dict[str, Any]:
    """POST to the token endpoint and return a validated token response."""
    try:
        async with _client() as client:
            response = await client.post(
                TOKEN_URL,
                data=form,
                headers=_headers(**{"Content-Type": "application/x-www-form-urlencoded"}),
            )
    except httpx.HTTPError as e:
        raise ChatGPTAuthError(
            "Couldn't reach ChatGPT. Check your connection and try again.",
            code="network_error" if during_sign_in else "chatgpt_network_error",
        ) from e

    if response.status_code == 200:
        try:
            tokens = response.json()
        except ValueError:
            tokens = None
        if (
            not isinstance(tokens, dict)
            or not str(tokens.get("access_token") or "").strip()
            or str(tokens.get("token_type") or "bearer").lower() != "bearer"
        ):
            raise ChatGPTAuthError(
                "ChatGPT sent an unexpected reply. Try again.",
                code="sign_in_failed" if during_sign_in else "chatgpt_refresh_failed",
            )
        if during_sign_in and not str(tokens.get("refresh_token") or "").strip():
            raise ChatGPTAuthError(
                "ChatGPT didn't allow Stimma to stay signed in. Try again.", code="sign_in_failed"
            )
        return tokens

    code = _oauth_error_code(response)
    if response.status_code == 429:
        raise ChatGPTAuthError(
            "ChatGPT is busy. Try again in a moment.",
            code="network_error" if during_sign_in else "chatgpt_rate_limited",
            retry_after=_retry_after_seconds(response.headers),
        )
    if during_sign_in:
        if code == "invalid_grant":
            raise ChatGPTAuthError("This sign-in expired. Try again.", code="sign_in_expired")
        raise ChatGPTAuthError("ChatGPT didn't finish the sign-in. Try again.", code="sign_in_failed")
    if code in _DEAD_REFRESH_CODES or code == "invalid_client":
        raise ChatGPTAuthError(
            "Your ChatGPT sign-in ended. Sign in again in Settings.",
            code="chatgpt_not_signed_in",
            relogin_required=True,
            oauth_error=code,
        )
    if response.status_code >= 500:
        raise ChatGPTAuthError(
            "Couldn't reach ChatGPT. Try again in a moment.", code="chatgpt_network_error"
        )
    raise ChatGPTAuthError(
        f"Refreshing your ChatGPT sign-in failed (HTTP {response.status_code}).",
        code="chatgpt_refresh_failed",
    )


# --- refresh ----------------------------------------------------------------


async def _refresh(account: ChatGPTAccount) -> str:
    refresh_token = _token_store.get()
    if not refresh_token:
        raise _not_signed_in()
    try:
        tokens = await _token_request({
            "grant_type": "refresh_token",
            "client_id": account.client_id,
            "refresh_token": refresh_token,
            "resource": RESOURCE,
        }, during_sign_in=False)
    except ChatGPTAuthError as e:
        if e.relogin_required:
            # The rotating token is dead; only a new sign-in recovers.
            _clear_session()
            if e.oauth_error == "invalid_client":
                # The registration itself is gone; the next sign-in registers anew.
                registration = load_registration()
                if registration.client_id == account.client_id:
                    registration.client_id = None
                    save_registration(registration)
        raise

    _store_tokens(tokens)
    if tokens.get("scope"):
        account.scopes = sorted(set(str(tokens["scope"]).split()))
    raw_plan = plan_from_claims(decode_jwt_claims(tokens.get("id_token")))
    if raw_plan:
        account.plan = plan_label(raw_plan)
    account.last_refresh = _now_iso()
    save_account(account)
    return _access_token  # type: ignore[return-value]


async def get_access_token(*, force_refresh: bool = False) -> str:
    """Return a usable access token for plan inference, refreshing when needed.

    Serialized on a lock: refresh tokens rotate, so two concurrent refreshes
    would race and one would invalidate the other's result.
    """
    account = load_account()
    if account is None:
        raise _not_signed_in("Sign in to ChatGPT in Settings.")
    if PLAN_SCOPE not in account.scopes:
        raise _not_signed_in("Sign in to ChatGPT again and allow Stimma to use your plan.")

    def _fresh() -> bool:
        return bool(_access_token) and time.time() < _access_expires_at - REFRESH_SKEW_SECONDS

    if not force_refresh and _fresh():
        return _access_token  # type: ignore[return-value]
    stale = _access_token
    async with _refresh_lock:
        # Another waiter may have refreshed while this one queued.
        if _fresh() and (not force_refresh or _access_token != stale):
            return _access_token  # type: ignore[return-value]
        from llm_resolver import is_ephemeral_plan_pacing

        pacing = is_ephemeral_plan_pacing()
        if pacing:
            from agent_runtime import plan_pacing
            plan_pacing.check("chatgpt")
        try:
            return await _refresh(account)
        except ChatGPTAuthError as exc:
            if pacing:
                from agent_runtime import plan_pacing
                plan_pacing.note("chatgpt", exc)
            raise


# --- sign-out ---------------------------------------------------------------


async def _revocation_endpoint() -> Optional[str]:
    try:
        async with _client(10.0) as client:
            response = await client.get(DISCOVERY_URL, headers=_headers())
        endpoint = response.json().get("revocation_endpoint") if response.status_code == 200 else None
    except Exception:
        return None
    return endpoint if isinstance(endpoint, str) and endpoint.startswith(f"{ISSUER}/") else None


async def _revoke(refresh_token: Optional[str], client_id: str, *, attempts: int = 1) -> bool:
    """Revoke a refresh token. True when OpenAI confirmed it."""
    if not refresh_token:
        return True
    endpoint = await _revocation_endpoint()
    if endpoint is None:
        return False
    for attempt in range(attempts):
        try:
            async with _client(10.0) as client:
                response = await client.post(
                    endpoint,
                    data={
                        "token": refresh_token,
                        "token_type_hint": "refresh_token",
                        "client_id": client_id,
                    },
                    headers=_headers(**{"Content-Type": "application/x-www-form-urlencoded"}),
                )
            if response.status_code == 200:
                return True
            if response.status_code < 500:
                return False
        except httpx.HTTPError:
            pass
        if attempt + 1 < attempts:
            await asyncio.sleep(0.5 * 2**attempt)
    return False


async def sign_out() -> bool:
    """End Stimma's ChatGPT session. True when OpenAI confirmed the revoke.

    Tokens are cleared locally either way. The client registration and host
    ID stay, so signing in again reuses the same registration.
    """
    account = load_account()
    refresh_token = _token_store.get()
    confirmed = True
    if account is not None and refresh_token:
        async with _refresh_lock:
            confirmed = await _revoke(_token_store.get(), account.client_id, attempts=3)
    _clear_session()
    return confirmed


# --- models -----------------------------------------------------------------

def parse_model_id(slug: str) -> Optional[tuple[str, tuple[int, ...]]]:
    """(series, version) for a plan model Stimma shows, else None (see ``ai_connections.model_series``)."""
    from ai_connections import model_series

    found = model_series.classify("chatgpt", slug)
    return (found.series, found.version) if found else None


def newest_per_series(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the newest model of each series, in the server's order."""
    from ai_connections import model_series

    keep = {id(entry) for entry, _ in model_series.newest(
        "chatgpt", [e for e in entries if isinstance(e, dict)], lambda e: str(e.get("id") or ""))}
    return [entry for entry in entries if id(entry) in keep]


def _efforts(item: dict[str, Any]) -> list[str]:
    raw = item.get("supported_reasoning_levels") or item.get("supported_reasoning_efforts") or []
    efforts = []
    for level in raw if isinstance(raw, list) else []:
        value = level.get("effort") if isinstance(level, dict) else level
        if isinstance(value, str) and value.strip():
            efforts.append(value.strip().lower())
    return efforts


async def fetch_models(access_token: str) -> list[dict[str, Any]]:
    """The account's live model list: ``visibility == "list"`` only, server order.

    Raises ``plan_not_supported`` for an account that can't use its plan here.
    """
    try:
        async with _client() as client:
            response = await client.get(
                MODELS_URL,
                headers=_headers(Authorization=f"Bearer {access_token}"),
            )
    except httpx.HTTPError as e:
        raise ChatGPTAuthError(
            "Couldn't reach ChatGPT to list models.", code="chatgpt_network_error"
        ) from e

    if response.status_code != 200:
        code = _oauth_error_code(response)
        if code == "subscription_sharing_user_not_eligible":
            raise _plan_not_supported()
        if response.status_code == 401:
            raise _not_signed_in()
        if response.status_code == 429:
            raise ChatGPTAuthError(
                "ChatGPT plan limit reached.",
                code="chatgpt_rate_limited",
                retry_after=_retry_after_seconds(response.headers),
            )
        raise ChatGPTAuthError(
            f"ChatGPT returned HTTP {response.status_code} listing models.",
            code="chatgpt_models_failed",
        )

    try:
        payload = response.json()
    except ValueError:
        payload = None
    items = payload.get("models") if isinstance(payload, dict) else None
    models: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        models.append({
            "id": slug,
            "name": str(item.get("display_name") or "").strip() or slug,
            "reasoning_efforts": _efforts(item),
            "default_reasoning_effort": (
                str(item.get("default_reasoning_level") or item.get("default_reasoning_effort") or "")
                .strip().lower() or None
            ),
            "context_length": item.get("context_window") or item.get("max_context_window"),
        })
    return models
