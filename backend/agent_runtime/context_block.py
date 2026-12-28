"""The ``<stimma-context v=N>`` block: what changes between turns, on the user message.

Memory, the notepad, the skills on offer, model identity, the artifact being
viewed and (in flow chats) program edits travel here; the stable parts stay
in the system prompt. A session gets the block in full when it starts,
resumes, is reseeded or compacts, and again whenever its content changes.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Optional


async def body(session, chat, workspace_dir: str, model_slug: Optional[str],
               artifact_context: Optional[dict] = None, extra: Optional[list[str]] = None) -> str:
    from agent.v2.stimpacks import list_skills
    from agent.v2.system_reminders import (
        build_artifact_context_reminder,
        build_memory_reminder,
        build_model_identity_reminder,
        build_skills_reminder,
        build_user_program_edit_reminder,
    )
    from agent.v2.tools.notepad import format_notepad_for_prompt

    from .dispatch import _enabled_skills

    parts: list[str] = []
    invoked = set(await _enabled_skills(session, chat.id, manual=parts))
    skills = build_skills_reminder(list_skills(), invoked, environment="flow" if chat.flow_id is not None else "chat")
    if skills:
        parts.append(skills)
    identity = build_model_identity_reminder(model_slug)
    if identity:
        parts.append(identity)
    from mcp_client.service import reminder as mcp_reminder
    connected = await mcp_reminder(session, chat)
    if connected:
        parts.append(connected)
    if chat.flow_id is not None:
        edits = build_user_program_edit_reminder(chat.flow_id)
        if edits:
            parts.append(edits)
    else:
        parts.append(build_memory_reminder(chat.id, chat.project_id))
    parts.append("<system-reminder>\n" + format_notepad_for_prompt(str(workspace_dir)) + "\n</system-reminder>")
    if artifact_context:
        artifact = await build_artifact_context_reminder(session, artifact_context)
        if artifact:
            parts.append(artifact)
    from productions.help import video_reminder; parts.append(await video_reminder(session, chat, artifact_context))  # productions/SEAMS.md
    parts.extend(extra or [])
    return "\n".join(p for p in parts if p)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def wrap(text: str, version: int) -> str:
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    return f"<stimma-context v={version}>\nCurrent time: {stamp}\n{text}\n</stimma-context>"
