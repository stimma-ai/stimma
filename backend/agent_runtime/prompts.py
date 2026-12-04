"""The system prompt for a runtime chat: Stimma's stable instructions, the same ones its own loop uses."""
from __future__ import annotations


async def system_prompt(session, chat) -> str:
    from agent.v2.agent_config import resolve_agent_config
    from agent.v2.prompts import get_system_prompt

    config = await resolve_agent_config(chat, session)
    return get_system_prompt(additional_instructions=config.additional_instructions)
