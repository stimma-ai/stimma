"""A chat's tools as MCP tools: the same list, with the same schemas, the in-process driver offers.

``inputSchema`` is the parameters object of the tool's function schema, so a
harness sees exactly what Stimma's own loop offers. The list comes from
``hosts.tools_for``: the registry's agent or flow tools for ordinary chats, and
a scoped chat's own tools (run by its screen or its caller) for scoped chats.
Tools that only read are marked ``readOnlyHint``, which lets Claude Code run
them in parallel; it runs every other MCP tool one at a time. ``finish`` isn't
offered: harnesses end turns on their own.
"""
from __future__ import annotations

from typing import Optional

from mcp.types import Tool, ToolAnnotations

from ..hosts import NOT_OFFERED, READ_ONLY, tools_for
from .grants import ChatGrant, Grant

__all__ = ["NOT_OFFERED", "READ_ONLY", "SERVER_NAME", "chat_tool_names", "for_grant", "qualified"]

SERVER_NAME = "stimma"


def chat_tool_names(tool_scope: str, hidden: frozenset = frozenset(), *, profile_id: Optional[str] = None,
                    chat_id: Optional[int] = None) -> list[str]:
    return [t.name for t in tools_for(profile_id, chat_id, tool_scope, hidden)]


def qualified(name: str) -> str:
    """The name a harness gives our tool (Claude Code: ``mcp__stimma__<name>``)."""
    return f"mcp__{SERVER_NAME}__{name}"


def for_grant(grant: Grant) -> list[Tool]:
    if not isinstance(grant, ChatGrant):
        return []
    from ..hosts import for_grant as hosted

    return [Tool(name=t.name, description=t.description, inputSchema=t.parameters,
                 annotations=ToolAnnotations(readOnlyHint=True) if t.read_only else None)
            for t in hosted(grant)]
