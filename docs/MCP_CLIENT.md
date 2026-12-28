# MCP servers the agent can use

Stimma is also an MCP client. In **Settings → MCP → Let Stimma use other tools**, a person connects MCP servers for one profile, and that profile's agent can call their tools. For Stimma's own MCP server, which other agents connect to, see [MCP_SERVER.md](MCP_SERVER.md).

## Connecting

| By | Details |
|---|---|
| Address | Streamable HTTP, with an optional bearer token and extra headers. Stimma connects for each call. |
| Command | A program on the computer running Stimma, with optional environment variables. It starts at the first call, is shared by the profile's chats, and stops after ten idle minutes. It gets a short list of ordinary variables such as `PATH`, never Stimma's own environment. |

The backend makes the connection. In a remote setup, `localhost` and commands mean the server, not the device showing Settings. OAuth sign-in isn't supported yet.

Tokens, headers and environment values are kept in the credential store. The API returns only their names. Pointing a server at another origin or command requires entering them again. Each saved connection has its own ID, which its secrets, running command and chat approvals belong to, so changing a connection starts all three afresh. Credentials a server repeats back in its output are hidden.

## What the agent gets

One tool, `mcp`, with `describe` and `call`. The context block lists the servers and their tools: with inputs when there are at most 15 tools, names only beyond that. It isn't available to Python in `run_code`, in flow chats, or in chats an outside agent drives over MCP.

Each tool is **Ask** (the default), **Allow** or **Off**. An approval can cover one call, the chat, or every chat in the profile. An approval is for the connection it was asked about, and an allowance is also tied to the tool's name, description and inputs. Stimma reads the tool list again before each call, and an allowed tool that has changed doesn't run until the person approves it again.

Descriptions and results are written by the server, and are labeled that way for the model. Text results are cut at 20,000 characters. Images and audio are named but not opened.

A call is sent once and times out after 60 seconds. When a call was sent but its outcome is unknown, the model is told it may have taken effect.

## Code

`backend/mcp_client/`: `connection.py` is the only module that uses the MCP SDK's client, `service.py` holds permissions and calls, and `routes.py` serves Settings. The tool is `backend/agent/v2/tools/mcp_call.py`.
