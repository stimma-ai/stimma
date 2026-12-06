"""Who a connection to the stateful MCP server is: a typed principal per bearer token.

A grant's kind chooses its tool list, its access check and its call path:

- ``chat``: minted by Stimma for one harness session of one chat. It reaches
  that chat's agent tools and nothing else, and is re-issued (the old one
  revoked at once) on every session start and resume. A delegated task's own
  session (``issue_child``) gets one beside the chat's, with fewer tools; it
  never revokes the chat's, and goes when the task ends or the chat's do.
- ``outside``: an outside assistant on a profile. The type exists so the
  server's seams take it; today's outside connections still use the
  stateless server and move here later.

Tokens are 32 random bytes, kept only as a SHA-256 in memory. Each grant owns
the MCP transport sessions opened with it: the session manager rejects a
request whose token belongs to another grant, and revoking a grant closes
its sessions.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import uuid
from dataclasses import dataclass
from typing import Callable, Optional, Union


@dataclass(frozen=True)
class ChatGrant:
    grant_id: str
    profile_id: str
    chat_id: int
    workspace_dir: str
    tool_scope: str  # "agent" | "flow"
    generation: int = 0
    kind: str = "chat"
    # The chat's resolved model for this session: what its calls run Stimma's own
    # model work on (a delegated task).
    model_slug: Optional[str] = None
    # Tools this session isn't offered (and can't call).
    hidden: frozenset = frozenset()
    # How a call that needs the user's permission asks: "pause" stops the chat
    # for the card (the chat's own session); "wait" puts the card up and waits
    # in place (a delegated task's session, whose caller can't unwind).
    approvals: str = "pause"
    child: bool = False  # a delegated task's own session, beside the chat's
    ephemeral: bool = False  # a throwaway forked turn: tools run in memory without mutating parent chat items

    @property
    def chat_key(self) -> tuple[str, int]:
        return self.profile_id, self.chat_id


@dataclass(frozen=True)
class OutsideGrant:
    grant_id: str
    profile_id: str
    connection_id: str
    kind: str = "outside"


Grant = Union[ChatGrant, OutsideGrant]


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class GrantStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[str, Grant] = {}
        # Revoked chat grants by token digest, so a stale token can tell its
        # chat that the harness lost its tools.
        self._revoked: dict[str, ChatGrant] = {}
        self._on_revoke: list[Callable[[str], None]] = []
        self._on_stale: list[Callable[[ChatGrant], None]] = []

    def on_revoke(self, callback: Callable[[str], None]) -> None:
        self._on_revoke.append(callback)

    def on_stale_use(self, callback: Callable[[ChatGrant], None]) -> None:
        self._on_stale.append(callback)

    def issue_chat(self, *, profile_id: str, chat_id: int, workspace_dir: str, tool_scope: str,
                   generation: int = 0, model_slug: Optional[str] = None,
                   hidden: frozenset = frozenset()) -> tuple[str, ChatGrant]:
        """A fresh token for a chat's session; every earlier token for that chat stops working."""
        self.revoke_chat(profile_id, chat_id)
        grant = ChatGrant(grant_id=f"chat-{uuid.uuid4().hex}", profile_id=profile_id, chat_id=chat_id,
                          workspace_dir=str(workspace_dir), tool_scope=tool_scope, generation=generation,
                          model_slug=model_slug, hidden=frozenset(hidden))
        return self._add(grant), grant

    def issue_child(self, *, profile_id: str, chat_id: int, workspace_dir: str, tool_scope: str,
                    generation: int = 0, model_slug: Optional[str] = None,
                    hidden: frozenset = frozenset()) -> tuple[str, ChatGrant]:
        """A token for a delegated task's own session in a chat; the chat's tokens keep working.

        Revoke it with :meth:`revoke_grant` when the task ends. Revoking the
        chat (its session restarting, Stop, deletion) revokes it too.
        """
        grant = ChatGrant(grant_id=f"task-{uuid.uuid4().hex}", profile_id=profile_id, chat_id=chat_id,
                          workspace_dir=str(workspace_dir), tool_scope=tool_scope, generation=generation,
                          model_slug=model_slug, hidden=frozenset(hidden), approvals="wait", child=True)
        return self._add(grant), grant

    def issue_fork(self, *, profile_id: str, chat_id: int, workspace_dir: str, tool_scope: str = "ephemeral",
                   generation: int = 0, model_slug: Optional[str] = None,
                   hidden: frozenset = frozenset()) -> tuple[str, ChatGrant]:
        """A token for an ephemeral forked turn off a parent chat; parent tokens keep working.

        Revoke with :meth:`revoke_grant` when the forked turn ends.
        """
        grant = ChatGrant(grant_id=f"fork-{uuid.uuid4().hex}", profile_id=profile_id, chat_id=chat_id,
                          workspace_dir=str(workspace_dir), tool_scope=tool_scope, generation=generation,
                          model_slug=model_slug, hidden=frozenset(hidden), approvals="wait", child=True,
                          ephemeral=True)
        return self._add(grant), grant

    def _add(self, grant: ChatGrant) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._live[_digest(token)] = grant
        return token

    def lookup(self, token: str) -> Optional[Grant]:
        digest = _digest(token)
        with self._lock:
            grant = self._live.get(digest)
            stale = None if grant else self._revoked.get(digest)
        if stale is not None:
            for callback in list(self._on_stale):
                callback(stale)
        return grant

    def revoke_chat(self, profile_id: str, chat_id: int, *, include_ephemeral: bool = False) -> list[str]:
        with self._lock:
            gone = [(d, g) for d, g in self._live.items()
                    if isinstance(g, ChatGrant) and g.profile_id == profile_id and g.chat_id == chat_id
                    and (include_ephemeral or not g.ephemeral)]
            for digest, grant in gone:
                del self._live[digest]
                if not grant.child and not grant.ephemeral:
                    self._revoked[digest] = grant
        ids = [g.grant_id for _, g in gone]
        for grant_id in ids:
            for callback in list(self._on_revoke):
                callback(grant_id)
        return ids

    def revoke_grant(self, grant_id: str) -> None:
        with self._lock:
            gone = [(d, g) for d, g in self._live.items() if g.grant_id == grant_id]
            for digest, grant in gone:
                del self._live[digest]
                # A delegated task's or ephemeral fork's late request says nothing about the chat's own session.
                if isinstance(grant, ChatGrant) and not grant.child and not grant.ephemeral:
                    self._revoked[digest] = grant
        if gone:
            for callback in list(self._on_revoke):
                callback(grant_id)

    def is_live(self, grant: Optional[Grant]) -> bool:
        if grant is None:
            return False
        with self._lock:
            return any(g.grant_id == grant.grant_id for g in self._live.values())

    def live_grants(self) -> list[Grant]:
        with self._lock:
            return list(self._live.values())


grants = GrantStore()
