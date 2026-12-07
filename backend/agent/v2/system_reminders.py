"""System reminder providers for the agent loop.

System reminders are runtime-injected, system-authored messages that become
model-visible conversation context. Changed reminders are appended as new
messages (wrapped in <system-reminder> tags), keeping earlier messages and
cached prefixes unchanged.

Each provider is a function that returns a list of reminder strings (already
wrapped in tags). The agent loop collects reminders from all providers and
passes them to build_messages().
"""

import json
from typing import List, Optional, Set

from sqlalchemy.ext.asyncio import AsyncSession

from .stimpacks import SkillInfo


def build_skills_reminder(
    all_skills: List[SkillInfo],
    invoked_skills: Set[str],
    environment: str = "chat",
) -> Optional[str]:
    """Build a system reminder listing skills eligible in this environment.

    ``environment`` is "chat" or "flow" — a skill appears only when its
    frontmatter opts into that surface. Skills already invoked in this
    conversation are omitted. Returns None when nothing is available.
    """
    eligible = [s for s in all_skills if getattr(s.environments, environment, False)]
    available = [
        s for s in eligible
        if s.qualified_name not in invoked_skills
        and s.slug not in invoked_skills
        and s.pack_name not in invoked_skills  # legacy: invoked by pack name
    ]
    if not available:
        return None

    lines = ["<system-reminder>", "Skills available if useful:", ""]
    for s in available:
        desc = s.description
        if s.provides:
            desc += f" (imports: {', '.join(s.provides)})"
        source = f"yours, overrides {s.overrides}" if s.overrides else s.pack_display_name
        lines.append(f"- {s.qualified_name}: {desc} [{source}]")
    lines.append("")
    if environment == "flow":
        # Flow builds are mostly plumbing; the historical failure mode was
        # loading skills into flows that didn't call for them. Chat keeps the
        # unhedged load-up-front instruction below.
        lines.append(
            "Invoke a skill only when the task actually calls for it — being "
            "listed here means it's available, not that it applies. When skills "
            "do apply, load them all up front, before starting work: loading a "
            "skill mid-task injects new instructions that can reset your focus "
            "and cause you to redo completed steps."
        )
    else:
        lines.append(
            "Load every skill that clearly applies up front, before starting "
            "work — loading a skill mid-task injects new instructions that can "
            "reset your focus and cause you to redo completed steps."
        )
    lines.append("</system-reminder>")
    return "\n".join(lines)


def build_model_identity_reminder(model_slug: Optional[str]) -> Optional[str]:
    """Tell the agent which model it is running as, by the name the user sees.

    Nothing else in the prompt says this, so the agent has no way to know its own
    capability ceiling. Skills that depend on a particular class of model — vector
    authoring, for instance, which is coordinate reasoning with no visual feedback
    until the render — can then say so to the user instead of silently doing a
    worse job.

    The *display name* is what goes in here, not ``LLMEndpointConfig.model``. That
    field holds a routing alias like ``agent-opus``, which an agent cannot match
    against a skill's list of model names and will misread as "some other model".

    Stated as a fact, with no instruction attached. What to do about it belongs to
    whatever skill actually cares.
    """
    from llm_resolver import model_display_name

    name = model_display_name(model_slug)
    if not name:
        return None
    return (
        "<system-reminder>\n"
        f"You are running as {name}. This is the model the user picked in the "
        "composer, and they can change it there.\n"
        "</system-reminder>"
    )


async def build_artifact_context_reminder(
    session: AsyncSession,
    artifact_context: Optional[dict],
) -> Optional[str]:
    """Tell the agent which artifact revision the user is looking at, and any unsaved control changes.

    ``artifact_context`` comes from the chat send-message payload as
    ``{asset_id, revision_id, revision_number, unsaved_props?, unsaved_note?}``.
    ``unsaved_props`` are the values the user has set with a Scalable Image's
    controls but not saved. Silent (returns None) when the user is viewing the
    current revision with nothing unsaved, or the revision no longer exists.
    """
    if not artifact_context:
        return None
    asset_id = artifact_context.get("asset_id")
    revision_id = artifact_context.get("revision_id")
    revision_number = artifact_context.get("revision_number")
    if not asset_id or not revision_id:
        return None
    unsaved_props = artifact_context.get("unsaved_props")
    if not isinstance(unsaved_props, dict) or not unsaved_props:
        unsaved_props = None

    from database import Asset, AssetRevision

    asset = await session.get(Asset, asset_id)
    if asset is None or asset.deleted_at is not None:
        return None
    is_current = asset.current_revision_id == revision_id
    if is_current and unsaved_props is None:
        return None

    lines: list[str] = []
    if not is_current:
        lines.append(
            f"The user is currently viewing revision {revision_number} (revision_id={revision_id}) "
            f"of asset {asset_id}, not its latest version. If they ask for changes, commit the "
            f"result with revises={asset_id} and parent_revision={revision_id} so the new revision "
            "branches from what they're looking at."
        )
    if unsaved_props is not None:
        revision = await session.get(AssetRevision, revision_id)
        if revision is not None and revision.asset_id == asset_id:
            note = artifact_context.get("unsaved_note")
            note = note.strip()[:300] if isinstance(note, str) and note.strip() else None
            # seed and t are their own rerender arguments; inside props they are ignored.
            own_args = {k: unsaved_props[k] for k in ("seed", "t") if k in unsaved_props}
            prop_values = {k: v for k, v in unsaved_props.items() if k not in own_args}
            values = json.dumps(prop_values, ensure_ascii=False, default=str)
            if len(values) > 2000:
                values = values[:2000] + "..."
            arg_text = "".join(
                f", {k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in own_args.items()
            )
            shown = [f"the props {values}"] if prop_values else []
            shown += [f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in own_args.items()]
            props_arg = "props={**these_values, **your_changes}" if prop_values else "props=your_changes"
            lines.append(
                f"On screen, revision {revision_number} (media_id={revision.primary_media_id}) shows "
                "changes the user made with its controls and has not saved"
                + (f" ({note})" if note else "")
                + f". The values on screen: {' and '.join(shown)}. When their request builds on what "
                f"they see, start from these values, e.g. stimma.draw.rerender("
                f"{revision.primary_media_id}, {props_arg}{arg_text})."
                + (
                    f" Pass {' and '.join(f'{k}=' for k in own_args)} as "
                    f"{'its own argument' if len(own_args) == 1 else 'their own arguments'}, "
                    "not inside props, or it has no effect."
                    if own_args else ""
                )
            )
    if not lines:
        return None
    return "<system-reminder>\n" + "\n".join(lines) + "\n</system-reminder>"


def build_user_program_edit_reminder(flow_id: int) -> Optional[str]:
    """Notify the agent that the user just edited program.py out-of-band.

    Consumes a one-shot marker file: returns a reminder the first time it sees
    one, and clears it. Subsequent turns see no reminder until the user edits
    again.
    """
    from flow_runtime import consume_user_program_edit_marker

    if not consume_user_program_edit_marker(flow_id):
        return None

    return (
        "<system-reminder>\n"
        "The user just saved an edit to program.py from the flow code view. "
        "Your in-context view of the file is stale. Re-read program.py "
        "before making any further edits to it; otherwise edit_file matches "
        "may fail or you may overwrite the user's changes.\n"
        "</system-reminder>"
    )


MEMORY_PROMPT_LIMIT = 4000


def build_memory_reminder(
    chat_id: int,
    project_id: Optional[int],
    *,
    include_chat: bool = True,
) -> str:
    """The memory files' current contents, as one reminder.

    Rebuilt every loop iteration; the conversation only gains a new copy when
    a file changed (see conversation._persist_prompt_context), so the system
    prompt and earlier messages stay cacheable while memory is edited.
    """
    import memory_store

    sections = [("memory/global.md", memory_store.read_global_memory())]
    if project_id is not None:
        sections.append(("memory/project.md", memory_store.read_project_memory_file(project_id)))
    if include_chat:
        sections.append(("memory/chat.md", memory_store.read_chat_memory(chat_id, project_id)))

    lines = ["<system-reminder>", "Current memory files:"]
    for path, content in sections:
        text = content.strip()
        if len(text) > MEMORY_PROMPT_LIMIT:
            text = text[:MEMORY_PROMPT_LIMIT] + f"\n... (truncated; only the first {MEMORY_PROMPT_LIMIT} characters are shown, so trim this file)"
        lines.append("")
        lines.append(f"### {path}")
        lines.append(text or "(empty)")
    if project_id is None:
        lines.append("")
        lines.append("This chat isn't in a project, so there is no project memory.")
    lines.append("</system-reminder>")
    return "\n".join(lines)
