"""The system prompt for a runtime chat: Stimma's stable instructions (a scoped chat: its kind's own)."""
from __future__ import annotations


async def system_prompt(session, chat) -> str:
    from agent.v2.agent_config import resolve_agent_config
    from agent.v2.prompts import get_system_prompt

    if getattr(chat, "scope_kind", None):
        from .scoped import kind_of

        spec = kind_of(chat)
        return spec.system_prompt() if spec is not None else ""
    config = await resolve_agent_config(chat, session)
    if chat.flow_id is not None:
        from agent.v2.flow_prompt import get_flow_system_prompt

        return get_flow_system_prompt(
            additional_instructions=config.additional_instructions,
            global_memory=config.global_memory,
            project_memory=config.project_memory,
        )
    return get_system_prompt(additional_instructions=config.additional_instructions)
