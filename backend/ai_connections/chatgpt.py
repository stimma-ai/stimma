"""ChatGPT plan connection: OpenAI's "Sign in with ChatGPT" for open-source apps.

There is no program to install; Stimma signs in itself (``chatgpt_auth``) and
calls the Responses API with the user's plan. A finished sign-in also puts the
account's models into Stimma's model pickers, as a provider of kind "chatgpt".
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import chatgpt_auth
from core.logging import get_logger

from . import model_series, sessions
from .base import Limit, Model, Session, SessionError, SessionInput, Status
from .connection import ModelList

log = get_logger(__name__)

# How long ``submit_input`` waits for the sign-in to finish before returning.
SUBMIT_WAIT_SECONDS = 20

_PASTE_PROMPT = "Paste the address of the page you land on."

def _session_error(error: chatgpt_auth.ChatGPTAuthError) -> SessionError:
    return SessionError(code=error.code, message=error.message)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def to_models(entries: list[dict[str, Any]]) -> list[Model]:
    """Newest model per series, with efforts and role defaults."""
    from llm_provider_catalog import chatgpt_model

    picked = chatgpt_auth.newest_per_series(entries)
    models = []
    for entry in picked:
        series, _ = chatgpt_auth.parse_model_id(entry["id"])  # type: ignore[misc]
        config = chatgpt_model("chatgpt", entry)
        models.append(Model(
            id=entry["id"],
            name=entry.get("name") or entry["id"],
            series=series,
            efforts=list(config.reasoning.levels),
        ))
    model_series.mark_defaults("chatgpt", models)
    return models


def remember_live_list(entries: list[dict[str, Any]]) -> None:
    """Save the list the plan just gave as the account's model list.

    The saved list is what the pickers are rebuilt from when the series list
    changes, so it is kept the same as the list the pickers were last built
    from.
    """
    try:
        account = chatgpt_auth.load_account()
        if account is not None and account.models != entries:
            account.models = list(entries)
            chatgpt_auth.save_account(account)
    except Exception as e:
        log.warning("Could not save the ChatGPT model list", reason=str(e))


def _older_than(entries: list[dict[str, Any]], models) -> bool:
    """True when ``entries`` predates ``models``: one of them is newer than anything in its series there."""
    ids = set()
    newest: dict[str, tuple] = {}
    for entry in entries:
        model_id = str(entry.get("id") or "")
        ids.add(model_id)
        found = model_series.series_of("chatgpt", model_id)
        if found and (found.series not in newest or found.version > newest[found.series]):
            newest[found.series] = found.version
    for model in models:
        if model.model_id in ids:
            continue
        found = model_series.series_of("chatgpt", model.model_id)
        if found and (found.series not in newest or found.version > newest[found.series]):
            return True
    return False


async def sync_model_settings(entries: list[dict[str, Any]], *, follow: bool = True):
    """Put the account's models into Stimma's model pickers.

    Rebuilds the provider entry of kind "chatgpt" from ``entries``. Per-model
    settings (enabled, prompt overrides) carry over by id, or from the older
    model of the same series when a newer one replaces it.

    With ``follow``, ``entries`` is a list the plan just gave: it also becomes
    the account's saved list, and model roles move to newer versions.
    Without it, ``entries`` is the saved list: roles stay, and a saved list
    older than the models shown now changes nothing.

    When the plan has no model Stimma can run, a connected plan's models are
    cleared (it stays connected); with nothing to clear, ``ValueError``.
    """
    import routes.models as models_route
    from config import LLMProviderConfig
    from llm_provider_catalog import PROVIDER_DEFAULTS, chatgpt_model

    providers = list(models_route.get_settings().llm_providers)
    provider = next((p for p in providers if p.kind == "chatgpt" and not p.deleted_at), None)
    if follow:
        remember_live_list(entries)
    elif provider is not None and _older_than(entries, provider.models):
        log.info("Saved ChatGPT model list is older than the one shown; keeping it")
        return provider
    entries = chatgpt_auth.newest_per_series(entries)
    if not entries and provider is None:
        raise ValueError("This plan includes no models Stimma can use.")

    if provider is None:
        provider = next((p for p in providers if p.kind == "chatgpt"), None)
    if provider is None:
        provider = LLMProviderConfig(
            id=f"chatgpt-{uuid4().hex[:10]}",
            kind="chatgpt",
            name=PROVIDER_DEFAULTS["chatgpt"]["name"],
            base_url=PROVIDER_DEFAULTS["chatgpt"]["base_url"],
            # No key: the access token is minted per request and the refresh
            # token stays in the OS credential store.
            api_key=None,
        )
        providers.append(provider)
    provider.base_url = PROVIDER_DEFAULTS["chatgpt"]["base_url"]

    previous = {model.id: model for model in provider.models}
    by_series = {}
    for model in provider.models:
        parsed = chatgpt_auth.parse_model_id(model.model_id)
        if parsed is not None:
            by_series.setdefault(parsed[0], model)
    refreshed = []
    for entry in entries:
        model = chatgpt_model(provider.id, entry)
        prior = previous.get(model.id)
        if prior is None:
            parsed = chatgpt_auth.parse_model_id(model.model_id)
            prior = by_series.get(parsed[0]) if parsed else None
        if prior is not None:
            model.enabled = prior.enabled
            model.content_policy_enabled = prior.content_policy_enabled
            model.extra_system_prompt = prior.extra_system_prompt
        refreshed.append(model)
    provider.models = refreshed

    now = _now_iso()
    provider.last_tested_at = now
    provider.last_test_passed = True
    provider.last_error = None
    provider.credentials_validated_at = now
    provider.deleted_at = None
    models_route._save_providers(providers)
    if follow:
        from .picker import follow_newer

        follow_newer("chatgpt", provider.id, refreshed)
    return provider


def remove_model_settings() -> None:
    """Take the plan's models out of the pickers after sign-out."""
    import routes.models as models_route

    providers = list(models_route.get_settings().llm_providers)
    now = _now_iso()
    changed = False
    for provider in providers:
        if provider.kind == "chatgpt" and not provider.deleted_at:
            provider.deleted_at = now
            changed = True
    if changed:
        models_route._save_providers(providers)


class ChatGPTProvider:
    kind = "chatgpt"

    async def status(self) -> Status:
        account = chatgpt_auth.load_account()
        if account is None or not chatgpt_auth.is_signed_in():
            return Status(kind="chatgpt", state="signed_out")
        limit = chatgpt_auth.current_limit(account)
        return Status(
            kind="chatgpt",
            state="connected",
            account=account.email,
            plan=account.plan,
            limit=Limit(resets_at=limit.get("resets_at")) if limit else None,
            manage_usage_url=manage_usage_url(),
        )

    async def list_models(self) -> list[Model]:
        account = chatgpt_auth.load_account()
        if account is None:
            return []
        model_series.refresh_soon()
        try:
            entries = await chatgpt_auth.fetch_models(await chatgpt_auth.get_access_token())
        except chatgpt_auth.ChatGPTAuthError as e:
            log.warning("ChatGPT model list unavailable; using the saved one", code=e.code)
            return ModelList(to_models(account.models), live=False)
        remember_live_list(entries)
        return ModelList(to_models(entries), live=True)

    async def connect(self, *, headless: bool) -> Session:
        existing = sessions.active("chatgpt")
        if existing is not None:
            return existing.session
        session = Session(kind="chatgpt")
        try:
            sign_in = await chatgpt_auth.start_sign_in()
        except chatgpt_auth.ChatGPTAuthError as e:
            session.phase = "error"
            session.error = _session_error(e)
            sessions.register(session)
            sessions.finish(session)
            return session
        session.auth_url = sign_in.auth_url
        if headless:
            session.phase = "waiting_for_input"
            session.input = SessionInput(kind="url", prompt=_PASTE_PROMPT)
        else:
            session.phase = "signing_in"
        entry = sessions.register(session)
        entry.state["sign_in"] = sign_in
        entry.task = asyncio.create_task(self._watch(session, sign_in))
        return session

    async def _watch(self, session: Session, sign_in: chatgpt_auth.SignIn) -> None:
        try:
            if sign_in.task is not None:
                await asyncio.shield(sign_in.task)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        def cancelled() -> bool:
            if session.phase == "cancelled" or sign_in.cancelled:
                session.phase = "cancelled"
                session.message = None
                return True
            return False

        try:
            session.input = None
            if cancelled():
                return
            if sign_in.account is None:
                session.phase = "error"
                session.message = None
                session.error = _session_error(sign_in.error or chatgpt_auth.ChatGPTAuthError(
                    "Sign-in didn't finish. Try again.", code="sign_in_failed"
                ))
                return
            if sign_in.account.models:
                from .picker import plan_connected, roles_without_model

                # Each wait below may end after the person cancelled; nothing is saved then.
                try:
                    await model_series.refresh()
                    if cancelled():
                        return
                    # Judged before the plan's models count, since automatic may pick them.
                    missing = await roles_without_model()
                    if cancelled():
                        return
                    await sync_model_settings(sign_in.account.models)
                except Exception as e:
                    log.warning("Could not add ChatGPT models to the pickers", reason=str(e))
                else:
                    if cancelled():
                        return
                    await plan_connected("chatgpt", to_models(sign_in.account.models), missing=missing)
            if cancelled():
                return
            session.phase = "done"
            session.message = None
        finally:
            sessions.finish(session)

    def _live(self, session: Session):
        entry = sessions.get(session.id)
        if entry is None or "sign_in" not in entry.state:
            return None
        return entry

    async def submit_input(self, session: Session, text: str) -> Session:
        entry = self._live(session)
        if entry is None or entry.session.phase not in sessions.ACTIVE_PHASES:
            return session
        live = entry.session
        try:
            chatgpt_auth.submit_callback_url(entry.state["sign_in"], text)
        except chatgpt_auth.ChatGPTAuthError as e:
            live.message = e.message
            return live
        live.phase = "signing_in"
        live.input = None
        live.message = "Finishing sign-in…"
        if entry.task is not None:
            await asyncio.wait({entry.task}, timeout=SUBMIT_WAIT_SECONDS)
        return live

    async def cancel(self, session: Session) -> Session:
        entry = self._live(session)
        if entry is None or entry.session.phase not in sessions.ACTIVE_PHASES:
            return entry.session if entry else session
        live = entry.session
        live.phase = "cancelled"
        live.input = None
        live.message = None
        await chatgpt_auth.cancel_sign_in(entry.state["sign_in"])
        if entry.task is not None:
            await asyncio.wait({entry.task}, timeout=5)
        return live

    async def sign_out(self) -> Status:
        existing = sessions.active("chatgpt")
        if existing is not None:
            await self.cancel(existing.session)
        confirmed = await chatgpt_auth.sign_out()
        try:
            remove_model_settings()
        except Exception as e:
            log.warning("Could not remove ChatGPT models from the pickers", reason=str(e))
        status = Status(kind="chatgpt", state="signed_out")
        if not confirmed:
            status.error = (
                "Signed out here, but ChatGPT didn't confirm it. "
                "You can disconnect Stimma in ChatGPT settings."
            )
        return status


provider = ChatGPTProvider()


def manage_usage_url() -> str:
    return chatgpt_auth.MANAGE_USAGE_URL


__all__ = ["provider", "ChatGPTProvider", "to_models", "sync_model_settings", "remember_live_list",
           "manage_usage_url"]
