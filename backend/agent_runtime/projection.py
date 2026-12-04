"""Driver events → the chat items and WebSocket events the chat UI already knows.

The only writer of assistant, thinking, steer and usage items for runtime
chats (dispatch writes tool_call/tool_result; tools write their own cards).
Item shapes match Stimma's own loop, so the frontend contract is unchanged.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Optional

from .usage import TurnUsage


class Projection:
    def __init__(self, chat_id: int, ws_manager) -> None:
        self.chat_id = chat_id
        self.ws = ws_manager
        self.usage = TurnUsage()
        self.thinking_item = None
        self.thinking_started = 0.0
        self.last_text_item = None
        self.produced = False
        self.error = None  # an errors.TurnError the turn ended with

    async def _add(self, session, item):
        session.add(item)
        await session.commit()
        await session.refresh(item)
        await self.ws.broadcast("chat_item_created", {"chat_id": self.chat_id, "item": item.to_dict()})
        return item

    async def _update(self, session, item, metadata: dict) -> None:
        item.item_metadata = json.dumps(metadata)
        await session.commit()
        await self.ws.broadcast("chat_item_updated", {"chat_id": self.chat_id, "item": item.to_dict()})

    async def reasoning(self, session, text: str) -> None:
        from database import ChatItem

        if self.thinking_item is None:
            self.thinking_started = time.monotonic()
            self.thinking_item = await self._add(session, ChatItem(
                chat_id=self.chat_id, item_type="assistant_message", message_text="",
                item_metadata=json.dumps({"thinking_status": "in_progress"})))
            self._thinking_text = ""
        self._thinking_text = (self._thinking_text + "\n\n" + text).strip()
        await self._close_thinking(session)

    async def _close_thinking(self, session) -> None:
        if self.thinking_item is None:
            return
        await self._update(session, self.thinking_item, {
            "thinking_status": "completed",
            "thinking_content": self._thinking_text,
            "thinking_duration_seconds": round(time.monotonic() - self.thinking_started, 2),
            "finished_at": datetime.utcnow().isoformat(),
        })
        self.thinking_item = None

    async def text(self, session, text: str, *, anchor: Optional[str], session_id: Optional[str],
                   user_uid: Optional[str]) -> None:
        from database import ChatItem

        await self._close_thinking(session)
        metadata = {"driver_anchor": {"session": session_id, "assistant_uuid": anchor, "user_uuid": user_uid}}
        self.last_text_item = await self._add(session, ChatItem(
            chat_id=self.chat_id, item_type="assistant_message", message_text=text,
            item_metadata=json.dumps(metadata)))
        if text.strip():
            self.produced = True

    async def user_message(self, session, payload: dict, *, steer_id: Optional[str] = None):
        """A steer (or other input) the harness took in, written where it was delivered."""
        from database import ChatItem

        metadata = dict(payload.get("item_metadata") or {})
        if steer_id:
            metadata["steer_id"] = steer_id
        if payload.get("workspace_files"):
            metadata["workspace_files"] = payload["workspace_files"]
        return await self._add(session, ChatItem(
            chat_id=self.chat_id, item_type="user_message", message_text=payload.get("message_text"),
            item_metadata=json.dumps(metadata)))

    async def finish(self, session) -> None:
        """End of a run: usage onto the last reply and out to the UI."""
        await self._close_thinking(session)
        if self.last_text_item is not None:
            try:
                metadata = json.loads(self.last_text_item.item_metadata or "{}")
            except (TypeError, ValueError):
                metadata = {}
            metadata["llm_usage"] = self.usage.metadata()
            await self._update(session, self.last_text_item, metadata)
        await self.ws.broadcast("llm_usage", self.usage.broadcast(self.chat_id))

    async def fail_thinking(self, session, text: str = "Interrupted by user.") -> None:
        if self.thinking_item is not None:
            await self._update(session, self.thinking_item, {
                "thinking_status": "failed", "thinking_content": text, "thinking_duration_seconds": 0})
            self.thinking_item = None
