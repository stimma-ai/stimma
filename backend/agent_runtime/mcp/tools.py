"""The chat agent's tools as MCP tools: same registry, same schemas.

``inputSchema`` is the parameters object of the tool's function schema
(``to_openai_schema``), so a harness sees exactly what Stimma's own loop
offers. Tools that only read are marked ``readOnlyHint``, which lets Claude
Code run them in parallel; it runs every other MCP tool one at a time.
``finish`` isn't offered: harnesses end turns on their own.
"""
from __future__ import annotations

from mcp.types import Tool, ToolAnnotations

from .grants import ChatGrant, Grant

READ_ONLY = frozenset({"read_file", "glob", "grep", "view_image", "media_info", "sdk_help"})
NOT_OFFERED = frozenset({"finish"})
SERVER_NAME = "stimma"


def chat_tool_names(tool_scope: str, hidden: frozenset = frozenset()) -> list[str]:
    from agent.v2 import tools as _registered  # noqa: F401 - registers the tools
    from agent.v2.tools_registry import get_tools_schema

    return [s["function"]["name"] for s in get_tools_schema(tool_scope)
            if s["function"]["name"] not in NOT_OFFERED and s["function"]["name"] not in hidden]


def qualified(name: str) -> str:
    """The name a harness gives our tool (Claude Code: ``mcp__stimma__<name>``)."""
    return f"mcp__{SERVER_NAME}__{name}"


def for_grant(grant: Grant) -> list[Tool]:
    if not isinstance(grant, ChatGrant):
        return []
    from agent.v2 import tools as _registered  # noqa: F401
    from agent.v2.tools_registry import get_tools_schema

    tools = []
    for schema in get_tools_schema(grant.tool_scope):
        function = schema["function"]
        if function["name"] in NOT_OFFERED or function["name"] in grant.hidden:
            continue
        annotations = ToolAnnotations(readOnlyHint=True) if function["name"] in READ_ONLY else None
        tools.append(Tool(name=function["name"], description=function.get("description") or "",
                          inputSchema=function["parameters"], annotations=annotations))
    return tools
