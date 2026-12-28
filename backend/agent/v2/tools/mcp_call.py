"""The ``mcp`` tool: the user's own MCP servers, through one tool."""

from ..tools_registry import ToolParameter, tool


@tool(
    name="mcp",
    description=(
        "Use a tool on an MCP server the user connected in Settings > MCP. Your context lists the servers and "
        "their tools. The user may be asked to approve a call."
    ),
    parameters=[
        ToolParameter(name="action", type="string", enum=["call", "describe"],
                      description="call runs a tool; describe returns a tool's full description and inputs."),
        ToolParameter(name="server", type="string", description="The server's name. Leave out to describe every server.",
                      required=False),
        ToolParameter(name="tool", type="string", description="The tool's exact name on that server.", required=False),
        ToolParameter(name="arguments", type="object", description="The tool's inputs, as it describes them.",
                      required=False),
    ],
)
async def mcp(action: str = "", server: str = "", tool: str = "", arguments=None, *, session=None, chat_id=None,
              _bound=None, **_) -> str:
    from database import Chat
    from mcp_client import service

    chat = await session.get(Chat, chat_id) if chat_id is not None else None
    args = service.normalize_args({"server": server, "tool": tool, "arguments": arguments, "_bound": _bound})
    if action == "describe":
        return await service.describe(session, chat, args)
    if action == "call":
        return await service.call(session, chat, args)
    return "Error: action must be 'call' or 'describe'."
