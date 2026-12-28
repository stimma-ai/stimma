"""Settings for the MCP servers the agent can use. Saved secrets are never sent back."""

import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core.dependencies import get_db_session

from . import connection, service
from .models import McpServer

router = APIRouter(prefix="/api/mcp/servers", tags=["mcp-servers"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60, pattern=r"^[^\r\n]+$")]
_HEADER = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_VARIABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# The connection sets these itself.
_RESERVED = {"accept", "connection", "content-length", "content-type", "host", "mcp-protocol-version",
             "mcp-session-id", "transfer-encoding"}


class Connection(BaseModel):
    """How to reach a server. A secret given as null keeps the saved value."""

    model_config = ConfigDict(extra="forbid")
    transport: Literal["http", "stdio"]
    url: str = Field(default="", max_length=2000)
    command: list[str] = Field(default_factory=list, max_length=100)
    token: Optional[str] = ""
    headers: dict[str, Optional[str]] = Field(default_factory=dict, max_length=20)
    env: dict[str, Optional[str]] = Field(default_factory=dict, max_length=40)


class Add(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    connection: Connection


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[Name] = None
    enabled: Optional[bool] = None
    connection: Optional[Connection] = None


class Permission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: Optional[str] = None  # every tool when left out
    mode: Literal["off", "ask", "allow"]
    fingerprint: str = ""  # the definition shown, needed to allow it


def _view(server: McpServer) -> dict:
    tools = []
    for tool in service.tools_of(server):
        value, changed = service.mode(server, tool)
        tools.append({"name": tool["name"], "title": tool["title"], "description": tool["description"][:2000],
                      "mode": value, "changed": changed, "fingerprint": service.fingerprint(tool)})
    return {
        "id": server.id, "name": server.name, "transport": server.transport, "enabled": server.enabled,
        "url": server.url or "", "command": json.loads(server.command_json or "[]"),
        "secrets": service.secret_names({}) | json.loads(server.secret_names_json or "{}"), "tools": tools,
    }


def _bad(message: str, status: int = 400, output: str = "") -> HTTPException:
    return HTTPException(status, {"message": message, "output": output})


async def _get(session, server_id: str) -> McpServer:
    server = next((s for s in await service.servers(session) if s.id == server_id), None)
    if server is None:
        raise _bad("This server was removed.", 404)
    return server


async def _name_free(session, name: str, server_id: Optional[str] = None) -> None:
    if any(s.name.casefold() == name.casefold() and s.id != server_id for s in await service.servers(session)):
        raise _bad("Another server already has this name.", 409)


def _values(given: dict, saved: dict, valid: re.Pattern, what: str) -> dict:
    values = {}
    for name, value in given.items():
        if not valid.match(name) or (valid is _HEADER and name.lower() in _RESERVED):
            raise _bad(f"“{name[:60]}” can't be used as {what}.")
        if value is None:
            if name not in saved:
                raise _bad(f"Enter a value for {name}.")
            value = saved[name]
        if any(c in value for c in "\r\n\0"):
            raise _bad(f"The value for {name} must be on one line.")
        values[name] = value
    return values


async def _apply(server: McpServer, new: Connection) -> dict:
    """Put a connection's settings on ``server`` and return its secrets. Saves nothing.

    Anything different makes it a new connection, with an id of its own.
    """
    command = [part for part in new.command if part]
    url = new.url.strip().split("#", 1)[0]
    if new.transport == "http":
        try:
            scheme, host, _ = service.origin(url)
        except ValueError:
            scheme = host = None
        if scheme not in ("http", "https") or not host:
            raise _bad("Enter an address that starts with http:// or https://.")
        if "@" in url.split("/")[2]:
            raise _bad("Enter the sign-in as a token or header, not in the address.")
        same_place = server.transport == "http" and service.origin(server.url) == service.origin(url)
    else:
        if not command:
            raise _bad("Enter the command that starts the server.")
        same_place = server.transport == "stdio" and json.loads(server.command_json or "[]") == command
    keeps = new.token is None or None in new.headers.values() or None in new.env.values()
    if keeps and not same_place:
        # What was saved for one server is never sent to another.
        raise _bad("This is a different server, so enter its token and keys again.")
    try:
        saved = await service.load_secrets(server) if same_place else {}
    except connection.McpFailure as exc:
        if keeps:
            raise _bad(str(exc)) from None
        saved = {}
    token = (saved.get("token") or "") if new.token is None else new.token.strip()
    if any(c.isspace() for c in token) or not token.isascii():
        raise _bad("The token can't contain spaces or special characters.")
    http = new.transport == "http"
    secrets = {
        "token": token if http else "",
        "headers": _values(new.headers, saved.get("headers") or {}, _HEADER, "a header") if http else {},
        "env": {} if http else _values(new.env, saved.get("env") or {}, _VARIABLE, "a variable"),
    }
    if not all(v.isascii() for v in secrets["headers"].values()):
        raise _bad("Header values can't contain special characters.")
    if len(json.dumps(secrets).encode()) > service.SECRET_LIMIT:
        raise _bad("The token and keys are too long to save.")
    same_endpoint = same_place and (not http or server.url == url)
    if not same_endpoint:
        server.permissions_json = "{}"
    unchanged = (same_endpoint and json.loads(server.secret_names_json or "{}") == service.secret_names(secrets)
                 and all((saved.get(key) or empty) == secrets[key]
                         for key, empty in (("token", ""), ("headers", {}), ("env", {}))))
    if not unchanged:
        server.connection_id = uuid.uuid4().hex
    server.transport = new.transport
    server.url = url if http else None
    server.command_json = None if http else json.dumps(command)
    return secrets


async def _read_tools(server: McpServer, secrets: dict) -> None:
    try:
        tools = await connection.list_tools(service.target_for(server, secrets))
    except connection.McpFailure as exc:
        raise _bad(str(exc), 502, exc.output) from None
    server.tools_json = json.dumps(tools)


async def _save(session, server: McpServer, secrets: dict) -> None:
    """Secrets first, under the connection's own id: a saved server always finds the ones it was saved with."""
    await service.save_secrets(server, secrets)
    try:
        await session.commit()
    except Exception:
        await service.drop_connection(server.connection_id)
        raise


@router.get("")
async def list_servers(session=Depends(get_db_session)):
    return {"servers": [_view(s) for s in await service.servers(session)]}


@router.post("")
async def add(body: Add, session=Depends(get_db_session)):
    """Connect to a server, and save it once that works."""
    await _name_free(session, body.name)
    server = McpServer(id=uuid.uuid4().hex, name=body.name, transport="", enabled=True, tools_json="[]",
                       permissions_json="{}", secret_names_json="{}")
    secrets = await _apply(server, body.connection)
    await _read_tools(server, secrets)
    await _name_free(session, body.name)  # connecting can take a while
    session.add(server)
    await _save(session, server, secrets)
    return _view(server)


@router.patch("/{server_id}")
async def change(server_id: str, body: Change, session=Depends(get_db_session)):
    server = await _get(session, server_id)
    before = server.connection_id
    if body.name is not None:
        await _name_free(session, body.name, server_id)
    with session.no_autoflush:
        if body.name is not None:
            server.name = body.name
        if body.enabled is not None:
            server.enabled = body.enabled
        if body.connection is not None:
            secrets = await _apply(server, body.connection)
            await _read_tools(server, secrets)
            if server.connection_id != before:
                await _save(session, server, secrets)
    await session.commit()
    if server.connection_id != before:
        await service.drop_connection(before)
    elif not server.enabled:
        await connection.close(service.connection_key(before))
    return _view(server)


@router.post("/{server_id}/refresh")
async def refresh(server_id: str, session=Depends(get_db_session)):
    """Connect again and read the tools the server has now."""
    server = await _get(session, server_id)
    try:
        secrets = await service.load_secrets(server)
    except connection.McpFailure as exc:
        raise _bad(str(exc)) from None
    await _read_tools(server, secrets)
    await session.commit()
    return _view(server)


@router.put("/{server_id}/permissions")
async def permit(server_id: str, body: Permission, session=Depends(get_db_session)):
    server = await _get(session, server_id)
    tools = [t for t in service.tools_of(server) if body.tool is None or t["name"] == body.tool]
    if body.tool is not None and not tools:
        raise _bad("The server no longer has this tool.", 404)
    if body.mode == "allow" and any(service.fingerprint(t) != body.fingerprint for t in tools):
        raise _bad("The server changed this tool. Check its description, then choose again.", 409)
    for tool in tools:
        service.set_mode(server, tool, body.mode)
    await session.commit()
    return _view(server)


@router.delete("/{server_id}")
async def remove(server_id: str, session=Depends(get_db_session)):
    server = await _get(session, server_id)
    server.deleted_at = datetime.utcnow()
    server.enabled = False
    server.secret_names_json = "{}"
    await session.commit()
    await service.drop_connection(server.connection_id)
    return {"removed": True}
