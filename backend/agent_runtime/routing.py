"""Which chats run through the runtime: those whose Agent model is a Claude plan model."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

RUNTIME_KINDS = frozenset({"claude"})


@dataclass(frozen=True)
class Route:
    kind: str
    provider_id: str
    model_id: str
    model_slug: str
    effort: Optional[str]


async def chat_route(session, chat) -> Optional[Route]:
    """The runtime route for this chat's Agent model, or None for Stimma's own loop."""
    from llm_resolver import _get_provider_model_config, _provider_for_model_slug, resolve_chat_effort, resolve_chat_model_slug

    project_slug = project_effort = None
    if chat.project_id:
        from sqlalchemy import select

        from database import Project
        row = (await session.execute(select(Project.chat_model_slug, Project.chat_effort)
                                     .where(Project.id == chat.project_id))).first()
        if row:
            project_slug, project_effort = row
    slug = resolve_chat_model_slug(chat.model_slug, project_slug)
    effort = resolve_chat_effort(chat.reasoning_effort, project_effort)
    provider = _provider_for_model_slug(slug)
    if provider is None or provider.kind not in RUNTIME_KINDS:
        return None
    config = _get_provider_model_config(slug, role="agent", effort=effort)
    model = next((m for m in provider.models if m.id == slug), None)
    model_id = getattr(config, "model", None) or (model.model_id if model else None)
    if not model_id:
        return None
    return Route(kind=provider.kind, provider_id=provider.id, model_id=model_id, model_slug=slug,
                 effort=getattr(config, "reasoning_level", None) if config else effort)


async def is_runtime_chat(session, chat) -> bool:
    return chat is not None and chat.flow_id is None and await chat_route(session, chat) is not None
