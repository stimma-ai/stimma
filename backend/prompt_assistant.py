"""The tool screen's assistant: a scoped chat of kind ``tool_screen``, one per tool tab.

It runs in the chat runtime like any chat (Claude and Antigravity plans in the
vendor's own agent with Stimma's MCP tools, everything else in process), on
the Fast slot (``tool_assistant``, the project's override honored), with its
own system prompt. Its tools (``prompt_agent_tools``) run in the open editor
that owns the chat. Each message carries the editor's state, which goes out as
the turn's context block, and the user's hand edits since the assistant last
acted, written before their words.
"""
from __future__ import annotations

import json
from typing import Optional

from agent_runtime import scoped

KIND = "tool_screen"
# Model requests per turn (in process) or turns (Claude): the browser loop it replaced allowed 8.
MAX_STEPS = 10
SEED = ("We've been working on this prompt together. That earlier conversation isn't available here, so "
        "work from the editor's current state above and the request below.")

_SCREEN_EDIT_LABELS = {"prompt": "prompt", "instructions": "Instructions"}


def system_prompt() -> str:
    from prompts import get_prompt

    return get_prompt("prompt_enhancement", "agent_system_prompt")


def render_screen_edits(text: str, edits: Optional[list]) -> str:
    """The user's hand edits written into their message, as the model should read them.

    The conversation otherwise records only the assistant's own edits, so its
    old tool calls are the most prominent copy of text the user has since
    replaced or cleared. The note stays on this message for the rest of the
    conversation.
    """
    notes = []
    for edit in edits or []:
        if not isinstance(edit, dict):
            continue
        label = _SCREEN_EDIT_LABELS.get(edit.get("field"))
        if not label:
            continue
        before, after = str(edit.get("before") or ""), str(edit.get("after") or "")
        if after.strip():
            notes.append(
                f"Since you last acted, the user changed the {label} themselves. That was "
                f"deliberate. What's there now replaces every earlier version in this "
                f"conversation: work from it, and don't bring back anything they removed "
                f"unless they ask for it.\n"
                f"Before: {json.dumps(before, ensure_ascii=False)}\n"
                f"Now: {json.dumps(after, ensure_ascii=False)}"
            )
        else:
            notes.append(
                f"Since you last acted, the user emptied the {label} themselves. That was "
                f"deliberate: the old text is gone, so don't copy any of it from earlier in "
                f"this conversation. Write only what this message asks for into the {label}, "
                f"even if that's just a fragment. They're drafting: writing it is the whole "
                f"request, unless they say to generate."
            )
    if not notes:
        return text
    return "<system-reminder>\n" + "\n\n".join(notes) + "\n</system-reminder>\n\n" + text


def editor_context(state_context: dict) -> str:
    """The editor's state on a message, as the model reads it: the state, then guidance it carries.

    Skill guidance (installed skills that target this tool) and attached
    elements' instructions are taken out of the state and given as guidance,
    so they read as instructions rather than data.
    """
    from routes.prompt_enhancement import element_guidance_text

    state = dict(state_context or {})
    skill_guidance = None
    notes = state.get("notes")
    if isinstance(notes, dict) and notes.get("skill_guidance"):
        notes = dict(notes)
        skill_guidance = str(notes.pop("skill_guidance"))
        state["notes"] = notes
    element_guidance = ""
    active = state.get("active_elements")
    if isinstance(active, dict):
        element_guidance = element_guidance_text(active, "tool_agent").strip()
        state["active_elements"] = {k: v for k, v in active.items() if k != "guidance"} | {"elements": [
            {k: v for k, v in e.items() if k != "instructions"}
            for e in active.get("elements") or [] if isinstance(e, dict)
        ]}
    state_json = json.dumps(state, ensure_ascii=False, indent=2)
    parts = [
        "<system-reminder>\n"
        "Editor state when the user sent the message below (before any tools you call now). "
        "After you call tools, rely on their results for what changed (or call read_editor): describe "
        "what YOU changed, and don't say something is 'already' set if your own tool calls just set it.\n"
        f"```json\n{state_json}\n```\n"
        "</system-reminder>"
    ]
    if element_guidance:
        parts.append(
            "<system-reminder>\n"
            "Elements attached on this tool (the editor state's active_elements lists what each placed). "
            "Weave their rules into the prompt when the user asks; a prompt-only element works "
            "through the prompt's words.\n"
            f"{element_guidance}\n"
            "</system-reminder>"
        )
    if skill_guidance:
        parts.append(
            "<system-reminder>\n"
            "Skill guidance for this tool (from the user's installed skills):\n\n"
            f"{skill_guidance}\n"
            "</system-reminder>"
        )
    return "\n".join(parts)


def _report(outcome: scoped.TurnOutcome) -> None:
    """One ``prompt_agent_step`` per turn (the event and properties the old per-step loop sent).

    A turn the user stopped isn't reported (the old loop had no such outcome).
    ``errorType`` stays in the closed agent list.
    """
    from telemetry import get_telemetry_client
    from telemetry_props import AGENT_ERROR_TYPES, llm_config_fields

    result = outcome.result
    if result.outcome == "canceled":
        return
    props = {**llm_config_fields(outcome.llm_config), "durationMs": outcome.duration_ms}
    if result.outcome == "error":
        code = {"plan_limit": "quota_exceeded", "signed_out": "llm_not_configured"}.get(
            result.error_code or "", result.error_code)
        props["status"] = "failed"
        props["errorType"] = code if code in AGENT_ERROR_TYPES else "other"
    elif result.refused:
        props["status"] = "failed"
        props["errorType"] = "refusal"
    else:
        props["status"] = "completed"
    get_telemetry_client().track("prompt_agent_step", props, category="prompt_agent")


def _kind() -> scoped.Kind:
    from prompt_agent_tools import READ_ONLY_TOOLS, TOOL_SCHEMAS

    return scoped.Kind(
        name=KIND, role="tool_assistant", system_prompt=system_prompt, client_tools=tuple(TOOL_SCHEMAS),
        read_only=READ_ONLY_TOOLS, context=editor_context, seed=SEED, thinking=False, max_steps=MAX_STEPS,
        correlation="prompt-agent", on_turn=_report,
    )


scoped.register(_kind())
