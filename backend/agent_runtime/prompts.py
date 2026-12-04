"""The system prompt for a runtime chat: Stimma's stable instructions, the same ones its own loop uses."""
from __future__ import annotations


async def system_prompt(session, chat) -> str:
    from agent.v2.agent_config import resolve_agent_config
    from agent.v2.prompts import get_system_prompt

    config = await resolve_agent_config(chat, session)
    if chat.flow_id is not None:
        from agent.v2.flow_prompt import build_available_models_section, get_flow_system_prompt

        return get_flow_system_prompt(
            additional_instructions=config.additional_instructions,
            global_memory=config.global_memory,
            project_memory=config.project_memory,
            available_models=await build_available_models_section(chat.project_id),
        )
    return get_system_prompt(additional_instructions=config.additional_instructions)
