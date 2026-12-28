"""The MCP servers a profile's agent can use."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, String, Text

from database import Base


class McpServer(Base):
    __tablename__ = "mcp_servers"
    id = Column(String, primary_key=True, default=lambda: uuid.uuid4().hex)
    name = Column(String, nullable=False)
    transport = Column(String, nullable=False)  # "http" or "stdio"
    url = Column(Text, nullable=True)
    command_json = Column(Text, nullable=True)  # the program and its arguments
    # A new value each time the address, command or secrets change. The secrets, the
    # running command and the chats' approvals belong to it, never to the server's name.
    connection_id = Column(String, nullable=False)
    # Which secrets are saved, by name. The values are in the credential store.
    secret_names_json = Column(Text, nullable=False, default="{}")
    enabled = Column(Boolean, nullable=False, default=True)
    # The tools as the server last described them.
    tools_json = Column(Text, nullable=False, default="[]")
    # {tool: {"mode": "allow"|"off", "fingerprint": ...}}. A tool that isn't here asks.
    permissions_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
