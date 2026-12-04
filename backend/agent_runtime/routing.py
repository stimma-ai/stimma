"""Which driver runs a chat's turns. Every chat runs through the runtime.

A chat whose Agent model is a Claude plan model runs through Claude Code,
and one on an Antigravity plan model through the Antigravity CLI (ACP);
every other model (ChatGPT plan, API keys, local servers, Stimma Cloud) runs
in process through Pydantic AI, which resolves the model on each request the
way Stimma always has (so ``auto``, ``local`` and Cloud slugs keep working,
and a model that can't run ends the turn with its own error).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

HARNESS_KINDS = frozenset({"claude", "antigravity"})
IN_PROCESS = "pydantic_ai"


@dataclass(frozen=True)
class Route:
    kind: str
    provider_id: str
    model_id: str
    model_slug: str
    effort: Optional[str]


async def chat_route(session, chat) -> Optional[Route]:
    """The runtime route for this chat's Agent model."""
    from llm_resolver import (
        _get_provider_model_config,
        _provider_for_model_slug,
        read_project_slot,
        resolve_chat_effort,
        resolve_chat_model_slug,
    )

    # The same project reader the chat's own model resolution uses: the Agent
    # slot's main column first, then the older per-role one.
    project_slug, project_effort = await read_project_slot(session, chat.project_id, "chat")
    slug = resolve_chat_model_slug(chat.model_slug, project_slug)
    effort = resolve_chat_effort(chat.reasoning_effort, project_effort)
    concrete = slug
    if slug == "auto":
        try:
            from llm_resolver import resolve_auto_slug
            concrete = await resolve_auto_slug("agent") or slug
        except Exception:  # noqa: BLE001 - the request resolves it again and reports any failure
            concrete = slug
    provider = _provider_for_model_slug(concrete)
    from privacy_lockdown import is_privacy_lockdown_enabled
    if provider is None or provider.kind not in HARNESS_KINDS or is_privacy_lockdown_enabled():
        # Under Privacy Lockdown no plan program starts: the in-process route
        # refuses a hosted model before any request goes out.
        return Route(kind=IN_PROCESS, provider_id=getattr(provider, "id", "") or "", model_id=concrete,
                     model_slug=slug, effort=effort)
    config = _get_provider_model_config(concrete, role="agent", effort=effort)
    model = next((m for m in provider.models if m.id == concrete), None)
    model_id = getattr(config, "model", None) or (model.model_id if model else None)
    if not model_id:
        # The plan model can't run right now; the in-process route reports why.
        return Route(kind=IN_PROCESS, provider_id=provider.id, model_id=concrete, model_slug=slug, effort=effort)
    return Route(kind=provider.kind, provider_id=provider.id, model_id=model_id, model_slug=concrete,
                 effort=getattr(config, "reasoning_level", None) if config else effort)


async def is_runtime_chat(session, chat) -> bool:
    """Every chat with a route runs through the runtime, flow chats included (each driver serves the flow tools)."""
    if chat is None:
        return False
    return await chat_route(session, chat) is not None
