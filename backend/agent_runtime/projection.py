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


COMPACTION_ITEM = "context_compaction"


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
        self.compaction_item = None  # the divider of a compaction still running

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
                   user_uid: Optional[str], source_item_id: Optional[int] = None) -> None:
        from database import ChatItem

        await self._close_thinking(session)
        metadata: dict = {"driver_anchor": {"session": session_id, "assistant_uuid": anchor, "user_uuid": user_uid}}
        if isinstance(source_item_id, int):
            metadata["source_item_id"] = source_item_id
        self.last_text_item = await self._add(session, ChatItem(
            chat_id=self.chat_id, item_type="assistant_message", message_text=text,
            item_metadata=json.dumps(metadata)))
        if text.strip():
            self.produced = True

    async def taken_in(self, session, rows: list) -> list:
        """Inputs the harness took in: each consumed once, a steer's chat item with it, in one transaction.

        Keyed by the input: an input already consumed (a second echo, or the
        same acceptance seen again after a restart) writes nothing, so a
        steer's item exists exactly once. Returns the items written.
        """
        from sqlalchemy import update

        from database import ChatItem, RuntimeInput

        from . import inputs

        written = []
        now = datetime.utcnow()
        for row in rows:
            claimed = await session.execute(
                update(RuntimeInput).where(RuntimeInput.id == row.id, RuntimeInput.state != "consumed")
                .values(state="consumed", consumed_at=now).execution_options(synchronize_session=False))
            if not claimed.rowcount or row.kind != "steer" or row.source_item_id is not None:
                continue
            payload = inputs.payload(row)
            metadata = dict(payload.get("item_metadata") or {})
            metadata["steer_id"] = row.input_uid
            if payload.get("workspace_files"):
                metadata["workspace_files"] = payload["workspace_files"]
            item = ChatItem(chat_id=self.chat_id, item_type="user_message", message_text=payload.get("message_text"),
                            item_metadata=json.dumps(metadata))
            session.add(item)
            await session.flush()
            await session.execute(update(RuntimeInput).where(RuntimeInput.id == row.id)
                                  .values(source_item_id=item.id).execution_options(synchronize_session=False))
            written.append(item)
        await session.commit()
        for item in written:
            await session.refresh(item)
            await self.ws.broadcast("chat_item_created", {"chat_id": self.chat_id, "item": item.to_dict()})
        if written:
            await self.ws.broadcast("chat_queue_updated", {
                "chat_id": self.chat_id,
                "items": await inputs.queue_snapshot(session, self.chat_id),
                "queue_version": inputs.bump_queue_version(self.chat_id),
            })
        return written

    # -- compaction dividers ------------------------------------------------------------
    # One ``context_compaction`` item where the conversation was made smaller to fit the
    # window. Never sent to a model: it only marks the spot in the transcript.

    async def compacting(self, session) -> None:
        from database import ChatItem

        await self._close_thinking(session)
        if self.compaction_item is None:
            self.compaction_item = await self._add(session, ChatItem(
                chat_id=self.chat_id, item_type=COMPACTION_ITEM,
                item_metadata=json.dumps({"compaction": {"state": "running"}})))

    async def compacted(self, session, event, *, stopped: bool = False) -> None:
        """Settle the running divider (or write one), from a driver's ``Compacted``."""
        from sqlalchemy import select

        from database import ChatItem

        if event.trigger == "trimmed":
            # Stimma's own loop: once per chat, where it first left messages out.
            exists = (await session.execute(select(ChatItem.id).where(
                ChatItem.chat_id == self.chat_id, ChatItem.item_type == COMPACTION_ITEM,
                ChatItem.item_metadata.contains('"state": "trimmed"')).limit(1))).first()
            if exists:
                return
            await self._close_thinking(session)
            await self._add(session, ChatItem(chat_id=self.chat_id, item_type=COMPACTION_ITEM,
                                              item_metadata=json.dumps({"compaction": {"state": "trimmed"}})))
            return
        if event.failed is not None:
            info = {"state": "stopped"} if stopped else {"state": "failed", "error": event.failed[:300]}
        else:
            info = {"state": "done", "trigger": event.trigger}
            if event.pre_tokens:
                info["pre_tokens"] = event.pre_tokens
            if event.post_tokens:
                info["post_tokens"] = event.post_tokens
                self.usage.context = event.post_tokens
        item, self.compaction_item = self.compaction_item, None
        if item is None:
            await self._close_thinking(session)
            await self._add(session, ChatItem(chat_id=self.chat_id, item_type=COMPACTION_ITEM,
                                              item_metadata=json.dumps({"compaction": info})))
        else:
            await self._update(session, item, {"compaction": info})

    async def finish(self, session) -> None:
        """End of a run: usage onto the last reply and out to the UI."""
        await self._close_thinking(session)
        if self.compaction_item is not None:
            # The run ended while the harness was still compacting (a stop, a lost session).
            item, self.compaction_item = self.compaction_item, None
            # Written in the turn's event session: this is another one.
            item = await session.merge(item)
            await self._update(session, item, {"compaction": {"state": "stopped"}})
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
