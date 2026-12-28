"""Tests for server-persisted chat queue, follow-up preferences, and interrupt-and-restart."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import select

from agent_runtime import actor as actor_module
from agent_runtime import inputs
from agent_runtime.actor import actors
from agent_runtime.drivers.base import Accepted, Text, TurnEnded
from agent_runtime.drivers.claude import ClaudeSession
from agent_runtime.mcp.endpoint import endpoint
from ai_connections.claude import provider as claude_provider
from ai_connections.connection import Located
from config import LLMProviderConfig, LLMProviderModelConfig, get_settings
from database import Chat, ChatItem, RuntimeInput
from utils.websocket import ws_manager


class Broadcasts:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.changed = asyncio.Event()

    async def broadcast(self, event, data, *args, **kwargs):
        self.events.append((event, data))
        self.changed.set()

    def of(self, event: str, chat_id: int | None = None) -> list[dict]:
        return [
            d for e, d in self.events
            if e == event and (chat_id is None or d.get("chat_id") == chat_id)
        ]

    async def wait(self, predicate, timeout: float = 10.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self.changed.clear()
                await self.changed.wait()


@dataclass
class ScriptedDriver:
    """In-memory programmable session for fast deterministic actor + route tests."""
    gates: dict[int, asyncio.Event] = field(default_factory=dict)
    started: dict[int, asyncio.Event] = field(default_factory=dict)
    sent: list = field(default_factory=list)
    interrupts: int = 0
    turn_index: int = 0
    hold_interrupt: bool = False
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)

    def gate(self, turn_no: int) -> asyncio.Event:
        return self.gates.setdefault(turn_no, asyncio.Event())

    def started_event(self, turn_no: int) -> asyncio.Event:
        return self.started.setdefault(turn_no, asyncio.Event())

    def install(self, monkeypatch, tmp_path: Path, broadcasts: Broadcasts) -> None:
        driver = self

        async def locate():
            return Located(path=tmp_path / "claude", source="own")

        async def start(self):
            self.client = object()

        async def send(self, item):
            driver.sent.append(item)
            if item.opens_turn:
                driver.turn_index += 1
                self._current_turn = driver.turn_index
                self._cancelled = False
                self._steers_this_turn = []
                driver.started_event(self._current_turn).set()
            else:
                self._steers_this_turn = getattr(self, "_steers_this_turn", [])
                self._steers_this_turn.append(item)

        async def interrupt(self):
            driver.interrupts += 1
            self._cancelled = True
            driver.interrupt_event.set()
            if not driver.hold_interrupt:
                t = getattr(self, "_current_turn", None)
                if t is not None and t in driver.gates:
                    driver.gates[t].set()

        async def close(self):
            self.client = None

        def events(self):
            async def stream():
                turn_no = getattr(self, "_current_turn", driver.turn_index)
                opening = [i for i in driver.sent if i.opens_turn][-1]
                yield Accepted(uid=opening.uid)
                gate = driver.gates.get(turn_no)
                if gate is not None:
                    await gate.wait()
                if getattr(self, "_cancelled", False):
                    yield TurnEnded(
                        session_id="s-fake",
                        subtype="cancelled",
                        is_error=False,
                        result=None,
                        taken_in=[opening.uid],
                        usage=None,
                        model_usage=None,
                        api_error_status=None,
                        terminal_reason="cancelled",
                    )
                    return
                taken = [opening.uid]
                for steer_item in list(getattr(self, "_steers_this_turn", [])):
                    yield Accepted(uid=steer_item.uid)
                    taken.append(steer_item.uid)
                yield Text(
                    text=f"Reply {turn_no}: {opening.text}",
                    message_id=f"m-{turn_no}",
                    anchor=f"a-{turn_no}",
                )
                yield TurnEnded(
                    session_id="s-fake",
                    subtype="success",
                    is_error=False,
                    result=None,
                    taken_in=taken,
                    usage=None,
                    model_usage=None,
                    api_error_status=None,
                    terminal_reason=None,
                )
            return stream()

        async def nothing(*args, **kwargs):
            return None

        monkeypatch.setattr(ws_manager, "broadcast", broadcasts.broadcast)
        monkeypatch.setattr(claude_provider, "locate", locate)
        monkeypatch.setattr(ClaudeSession, "start", start)
        monkeypatch.setattr(ClaudeSession, "send", send)
        monkeypatch.setattr(ClaudeSession, "interrupt", interrupt)
        monkeypatch.setattr(ClaudeSession, "close", close)
        monkeypatch.setattr(ClaudeSession, "events", events)
        monkeypatch.setattr(endpoint, "attached", lambda grant_id: {"initialize", "tools/list"})
        monkeypatch.setattr(actor_module, "_prepare_workspace", nothing)
        monkeypatch.setattr(actor_module, "STEER_GRACE_SECONDS", 0.05)


@pytest.fixture
def claude_slug():
    settings = get_settings()
    slug = "claude-queue-test:claude-opus-5-5"
    model = LLMProviderModelConfig(
        id=slug,
        model_id="claude-opus-5-5",
        name="Claude Queue Test",
        max_context_tokens=64_000,
        content_policy_enabled=False,
        input_modalities=["text", "image"],
    )
    entry = LLMProviderConfig(
        id="claude-queue-test",
        kind="claude",
        name="Claude Queue Test",
        base_url="",
        models=[model],
    )
    before = list(settings.llm_providers)
    settings.llm_providers = [p for p in before if p.id != entry.id] + [entry]
    yield slug
    settings.llm_providers = before


@pytest.fixture(autouse=True)
async def _cleanup_runtime_state():
    from agent_runtime import admission
    yield
    await actors.shutdown()
    admission._gates.clear()
    inputs._queue_versions.clear()


async def _make_chat(db_session, slug: str, name: str = "Queue test") -> int:
    async with db_session() as session:
        chat = Chat(name=name, model_slug=slug)
        session.add(chat)
        await session.commit()
        return chat.id


async def _user_messages(db_session, chat_id: int) -> list[ChatItem]:
    async with db_session() as session:
        rows = (await session.execute(
            select(ChatItem)
            .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "user_message")
            .order_by(ChatItem.id)
        )).scalars().all()
        return list(rows)


async def test_persisted_queue_crud_reorder_attachments_and_fifo_drain(
    client, db_session, claude_slug, monkeypatch, tmp_path
):
    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    turn2_gate = driver.gate(2)
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug, "Queue FIFO")
    try:
        # Start turn 1 and hold it open.
        r = await client.post(
            f"/api/chats/{chat_id}/items",
            json={"item_type": "user_message", "message_text": "Turn one"},
        )
        assert r.status_code == 200
        await asyncio.wait_for(driver.started_event(1).wait(), 5)

        # Queue 3 follow-up items with attachments, flow refs, selected_media_ids, artifact_context.
        q1 = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={
                "mode": "queue",
                "message_text": "> [Ref: Node A]\n\nFirst followup",
                "attachments": [{"media_id": 11, "filename": "a.png", "path": "/tmp/a.png"}],
                "selected_media_ids": [11, 12],
                "artifact_context": {"asset_id": 5, "revision_id": 9, "revision_number": 2},
            },
        )
        assert q1.status_code == 200 and q1.json()["status"] == "queued"
        uid1 = q1.json()["item"]["id"]

        q2 = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Second followup"},
        )
        assert q2.status_code == 200
        uid2 = q2.json()["item"]["id"]

        q3 = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Third followup"},
        )
        assert q3.status_code == 200
        uid3 = q3.json()["item"]["id"]

        # GET /queue persists across reloads with full metadata.
        expected_attachment = {"media_id": 11, "filename": "a.png", "path": "/tmp/a.png", "workspace_ref": None}
        listing = (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"]
        assert [i["id"] for i in listing] == [uid1, uid2, uid3]
        assert listing[0]["attachments"] == [expected_attachment]
        assert listing[0]["selected_media_ids"] == [11, 12]
        assert listing[0]["artifact_context"] == {"asset_id": 5, "revision_id": 9, "revision_number": 2}
        assert all(i["editable"] is True and i["mode"] == "queue" for i in listing)

        # Edit item 2.
        edited = await client.patch(
            f"/api/chats/{chat_id}/queue/{uid2}",
            json={"message_text": "Second edited"},
        )
        assert edited.status_code == 200
        assert edited.json()["item"]["text"] == "Second edited"

        # Reorder: move uid3 to front, uid1 second, uid2 last.
        reordered = await client.put(
            f"/api/chats/{chat_id}/queue/order",
            json={"ids": [uid3, uid1, uid2]},
        )
        assert reordered.status_code == 200
        assert [i["id"] for i in reordered.json()["items"]] == [uid3, uid1, uid2]

        # Delete uid2 before it drains.
        deleted = await client.delete(f"/api/chats/{chat_id}/queue/{uid2}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"]["id"] == uid2
        assert [i["id"] for i in deleted.json()["items"]] == [uid3, uid1]

        # Release turn 1 -> server drains ONE followup (uid3) into turn 2, leaving uid1 editable!
        turn1_gate.set()
        await asyncio.wait_for(driver.started_event(2).wait(), 5)

        # While turn 2 is running with uid3, uid3 is no longer editable (409),
        # while uid1 is STILL editable in the queue.
        conflict_edit = await client.patch(
            f"/api/chats/{chat_id}/queue/{uid3}",
            json={"message_text": "Too late"},
        )
        assert conflict_edit.status_code == 409
        conflict_del = await client.delete(f"/api/chats/{chat_id}/queue/{uid3}")
        assert conflict_del.status_code == 409
        conflict_promote = await client.post(f"/api/chats/{chat_id}/queue/{uid3}/steer")
        assert conflict_promote.status_code == 409
        conflict_reorder = await client.put(
            f"/api/chats/{chat_id}/queue/order",
            json={"ids": [uid3, uid1]},
        )
        assert conflict_reorder.status_code == 409

        remaining = (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"]
        assert [i["id"] for i in remaining] == [uid1]
        assert remaining[0]["editable"] is True

        # Release turn 2 -> server drains uid1 automatically into turn 3.
        turn2_gate.set()
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 3, timeout=10)

        # Queue is now empty, and materialized user messages kept exact order + metadata.
        assert (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"] == []
        users = await _user_messages(db_session, chat_id)
        assert [u.message_text for u in users] == [
            "Turn one",
            "Third followup",
            "> [Ref: Node A]\n\nFirst followup",
        ]
        meta1 = json.loads(users[2].item_metadata)
        assert meta1["queued_input_id"] == uid1
        assert json.loads(users[2].media_ids) == [11, 12]
        assert meta1["attachments"] == [expected_attachment]
        async with db_session() as session:
            q1_row = (await session.execute(
                select(RuntimeInput).where(RuntimeInput.input_uid == uid1)
            )).scalar_one()
            assert q1_row.state == "consumed"
            assert inputs.payload(q1_row)["artifact_context"] == {
                "asset_id": 5, "revision_id": 9, "revision_number": 2
            }
        assert len(broadcasts.of("chat_queue_updated", chat_id)) >= 5
    finally:
        await actors.shutdown()


async def test_promote_queued_to_steer_and_stop_holds_followups(
    client, db_session, claude_slug, monkeypatch, tmp_path
):
    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug, "Promote & Stop")
    try:
        await client.post(
            f"/api/chats/{chat_id}/items",
            json={"item_type": "user_message", "message_text": "Start work"},
        )
        await asyncio.wait_for(driver.started_event(1).wait(), 5)

        q1 = (await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Promote me"},
        )).json()["item"]["id"]
        q2 = (await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Stay queued"},
        )).json()["item"]["id"]

        # Promote q1 to steer while turn 1 is active.
        promoted = await client.post(f"/api/chats/{chat_id}/queue/{q1}/steer")
        assert promoted.status_code == 200
        assert promoted.json()["status"] == "steered"
        items_now = promoted.json()["items"]
        by_id = {i["id"]: i for i in items_now}
        assert by_id[q1]["mode"] == "steer" and by_id[q1]["steering"] is True and by_id[q1]["editable"] is False
        assert by_id[q2]["mode"] == "queue" and by_id[q2]["editable"] is True

        # Editing an already-steered item fails cleanly with 409.
        assert (await client.patch(f"/api/chats/{chat_id}/queue/{q1}", json={"message_text": "nope"})).status_code == 409

        # Stop the turn -> q2 stays persisted & held (does NOT auto-drain), while turn 1 cancels.
        stop_resp = await client.post(f"/api/chats/{chat_id}/stop", json={})
        assert stop_resp.status_code == 200
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 1, timeout=10)
        await asyncio.sleep(0.15)
        assert driver.turn_index == 1, "Stop must hold queued followups rather than auto-draining"

        held = (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"]
        q2_held = [i for i in held if i["id"] == q2][0]
        assert q2_held["held"] is True and q2_held["editable"] is True

        # Manually sending the held item starts a turn with it immediately.
        sent = await client.post(f"/api/chats/{chat_id}/queue/{q2}/steer")
        assert sent.status_code == 200
        assert sent.json()["status"] == "sent"
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 2, timeout=10)
        users = await _user_messages(db_session, chat_id)
        assert any(u.message_text == "Stay queued" for u in users)
    finally:
        await actors.shutdown()


async def test_restart_from_composer_and_from_queued_preserves_remaining_queue(
    client, db_session, claude_slug, monkeypatch, tmp_path
):
    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    driver.gate(1)  # Turn 1 blocks until interrupted
    turn2_gate = driver.gate(2)  # Turn 2 (composer restart) blocks until interrupted by queued restart
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug, "Restart test")
    try:
        # Start turn 1 and queue two followups behind it.
        await client.post(
            f"/api/chats/{chat_id}/items",
            json={"item_type": "user_message", "message_text": "Off-track turn"},
        )
        await asyncio.wait_for(driver.started_event(1).wait(), 5)

        q1 = (await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Queued one"},
        )).json()["item"]["id"]
        q2 = (await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Queued two"},
        )).json()["item"]["id"]

        # 1) Single-action restart from composer interrupts turn 1 and starts turn 2 immediately,
        #    leaving q1 and q2 queued (not lost, not double-sent).
        r_comp = await client.post(
            f"/api/chats/{chat_id}/restart",
            json={"message_text": "Course correction"},
        )
        assert r_comp.status_code == 200, r_comp.text
        assert r_comp.json()["interrupted"] is True
        await asyncio.wait_for(driver.started_event(2).wait(), 5)
        assert driver.interrupts == 1

        # Both queued items must still be present and unheld (ready to drain after turn 2).
        q_after = (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"]
        assert [i["id"] for i in q_after] == [q1, q2]
        assert all(i["held"] is False for i in q_after)

        # 2) Single-action restart directly from queued item q2 interrupts turn 2,
        #    runs q2 immediately as turn 3, and then automatically drains q1 as turn 4!
        r_queued = await client.post(f"/api/chats/{chat_id}/queue/{q2}/restart", json={})
        assert r_queued.status_code == 200, r_queued.text
        assert r_queued.json()["interrupted"] is True
        turn2_gate.set()

        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 4, timeout=10)

        assert (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"] == []
        users = await _user_messages(db_session, chat_id)
        texts = [u.message_text for u in users]
        assert texts.count("Course correction") == 1
        assert texts.count("Queued two") == 1
        assert texts.count("Queued one") == 1
        # Verify stop markers were written and exact turn order:
        # Off-track -> stop -> Course correction -> stop -> Queued two -> Queued one
        stop_indices = [i for i, u in enumerate(users) if json.loads(u.item_metadata or "{}").get("stop_event")]
        assert len(stop_indices) == 2
        idx_course = texts.index("Course correction")
        idx_q2 = texts.index("Queued two")
        idx_q1 = texts.index("Queued one")
        assert stop_indices[0] < idx_course < stop_indices[1] < idx_q2 < idx_q1
    finally:
        await actors.shutdown()


async def test_clear_chat_drops_persisted_queue_and_broadcasts_empty(
    client, db_session, claude_slug, monkeypatch, tmp_path
):
    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug, "Clear queue")
    try:
        await client.post(
            f"/api/chats/{chat_id}/items",
            json={"item_type": "user_message", "message_text": "Turn 1"},
        )
        await asyncio.wait_for(driver.started_event(1).wait(), 5)
        await client.post(f"/api/chats/{chat_id}/queue", json={"mode": "queue", "message_text": "Will be cleared"})
        assert len((await client.get(f"/api/chats/{chat_id}/queue")).json()["items"]) == 1

        turn1_gate.set()
        await client.post(f"/api/chats/{chat_id}/stop", json={})
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 1, timeout=10)

        clear_resp = await client.post(f"/api/chats/{chat_id}/clear")
        assert clear_resp.status_code == 200
        assert (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"] == []
        assert broadcasts.of("chat_queue_updated", chat_id)[-1]["items"] == []
    finally:
        await actors.shutdown()


async def test_followup_mode_preference_persists_and_broadcasts_ws(client, monkeypatch):
    broadcasts = Broadcasts()
    monkeypatch.setattr(ws_manager, "broadcast", broadcasts.broadcast)

    # S10: Unrelated preference updates must NOT broadcast preference_updated.
    other_resp = await client.put("/api/preferences/unrelated_setting", json={"secret": "do-not-broadcast"})
    assert other_resp.status_code == 200
    assert [d for e, d in broadcasts.events if e == "preference_updated"] == []

    put_resp = await client.put("/api/preferences/chat_followup_mode", json={"mode": "queue"})
    assert put_resp.status_code == 200
    assert put_resp.json()["key"] == "chat_followup_mode"

    get_resp = await client.get("/api/preferences/chat_followup_mode")
    assert get_resp.status_code == 200
    assert get_resp.json()["value"] == {"mode": "queue"}

    pref_events = [d for e, d in broadcasts.events if e == "preference_updated"]
    assert pref_events == [{"key": "chat_followup_mode", "value": {"mode": "queue"}}]


async def test_restart_barrier_blocks_competing_turn_and_keeps_unwind_followups_queued(
    client, db_session, claude_slug, tmp_path, monkeypatch
):
    """S1: During restart unwind, admission stays fenced, competing sends/steers cannot open a turn,
    and follow-ups enqueued during unwind stay queued (not held) and drain after restart completes."""
    from agent_runtime import admission
    from core.profile_context import get_current_profile

    broadcasts = Broadcasts()
    driver = ScriptedDriver(hold_interrupt=True)
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug)
    try:
        # Start turn 1 and wait until it is actively running.
        await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": "Turn 1"})
        await asyncio.wait_for(driver.started_event(1).wait(), timeout=10)

        # Trigger restart in background; driver holds unwind until we release turn1_gate.
        restart_task = asyncio.create_task(
            client.post(f"/api/chats/{chat_id}/restart", json={"message_text": "Restart prompt"})
        )
        await asyncio.wait_for(driver.interrupt_event.wait(), timeout=10)

        actor = actors.get(get_current_profile(), chat_id)
        assert actor is not None
        assert actor._restarting is True
        assert admission.gate(actor.key).fenced is True

        # Follow-up added during restart unwind must stay queued (NOT held) and not start a turn.
        q_resp = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Follow-up added during unwind"},
        )
        assert q_resp.status_code == 200
        assert q_resp.json()["item"]["held"] is False

        # Competing steer from another tab must NOT materialize a user turn or reopen admission.
        s_resp = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "steer", "message_text": "Competing steer during unwind"},
        )
        assert s_resp.status_code == 200
        assert s_resp.json()["status"] == "steered"

        # Competing normal send must NOT start a second turn or reopen admission while unwinding.
        m_resp = await client.post(
            f"/api/chats/{chat_id}/items",
            json={"item_type": "user_message", "message_text": "Competing send during unwind"},
        )
        assert m_resp.status_code == 200
        await asyncio.sleep(0.05)
        assert driver.turn_index == 1
        assert admission.gate(actor.key).fenced is True

        # Release turn 1 unwind -> restart commits, runs turn 2, and drains the unwind follow-up in turn 3!
        turn1_gate.set()
        restart_resp = await asyncio.wait_for(restart_task, timeout=10)
        assert restart_resp.status_code == 200

        await asyncio.wait_for(driver.started_event(2).wait(), timeout=10)
        await asyncio.wait_for(driver.started_event(3).wait(), timeout=10)
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 3, timeout=10)

        opening_texts = [i.text for i in driver.sent if i.opens_turn]
        assert any("Restart prompt" in t for t in opening_texts[1:2])
        assert any("Follow-up added during unwind" in t for t in opening_texts[2:])
        assert (await client.get(f"/api/chats/{chat_id}/queue")).json()["items"] == []
    finally:
        await actors.shutdown()


async def test_live_steer_and_promote_include_artifact_context_reminder(
    client, db_session, claude_slug, tmp_path, monkeypatch
):
    """S2: Live steer and promote-to-steer include the pinned artifact revision reminder."""
    from database import Asset

    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    # Create an asset whose current revision differs from the pinned revision so the reminder fires.
    async with db_session() as session:
        asset = Asset(title="hero.png", asset_type="image", current_revision_id=202)
        session.add(asset)
        await session.commit()
        await session.refresh(asset)
        asset_id = asset.id
    pinned = {"asset_id": asset_id, "revision_id": 101, "revision_number": 1}

    chat_id = await _make_chat(db_session, claude_slug)
    try:
        await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": "Turn 1"})
        await asyncio.wait_for(driver.started_event(1).wait(), timeout=10)

        # 1. Direct live steer with artifact_context.
        steer_resp = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "steer", "message_text": "Adjust contrast on rev 1", "artifact_context": pinned},
        )
        assert steer_resp.status_code == 200
        assert steer_resp.json()["status"] == "steered"

        # 2. Queued follow-up promoted to live steer with artifact_context.
        q_resp = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Crop border on rev 1", "artifact_context": pinned},
        )
        assert q_resp.status_code == 200
        uid = q_resp.json()["item"]["id"]
        promo_resp = await client.post(f"/api/chats/{chat_id}/queue/{uid}/steer")
        assert promo_resp.status_code == 200
        assert promo_resp.json()["status"] == "steered"

        steers_sent = [i for i in driver.sent if not i.opens_turn]
        assert len(steers_sent) == 2
        for sent_steer, expected_msg in zip(steers_sent, ["Adjust contrast on rev 1", "Crop border on rev 1"]):
            assert f"revises={asset_id} and parent_revision=101" in sent_steer.text
            assert expected_msg in sent_steer.text

        turn1_gate.set()
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 1, timeout=10)
    finally:
        await actors.shutdown()


async def test_stale_queued_restart_409_does_not_cancel_timers_or_permissions(
    client, db_session, claude_slug, tmp_path, monkeypatch
):
    """S6: Restarting an already-claimed queue item rejects with 409 before applying Stop side effects."""
    from agent.v2 import timers as timers_module
    from agent.v2 import tool_permission_gate

    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    side_effects: list[str] = []
    monkeypatch.setattr(timers_module, "note_stop", lambda cid: side_effects.append(f"note_stop:{cid}"))

    async def fake_end_timers(session, cid, reason="stopped"):
        side_effects.append(f"end_timers:{cid}:{reason}")

    monkeypatch.setattr(timers_module, "end_timers", fake_end_timers)
    monkeypatch.setattr(
        tool_permission_gate,
        "close_chat_requests",
        lambda cid, delegated_only=False: side_effects.append(f"close_perm:{cid}:{delegated_only}"),
    )

    chat_id = await _make_chat(db_session, claude_slug)
    try:
        await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": "Turn 1"})
        await asyncio.wait_for(driver.started_event(1).wait(), timeout=10)

        q_resp = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Already claimed"},
        )
        uid = q_resp.json()["item"]["id"]

        # Simulate the item already being claimed by a turn.
        async with db_session() as session:
            row = (
                await session.execute(
                    select(RuntimeInput).where(RuntimeInput.chat_id == chat_id, RuntimeInput.input_uid == uid)
                )
            ).scalar_one()
            row.state = "sent"
            await session.commit()

        resp = await client.post(f"/api/chats/{chat_id}/queue/{uid}/restart", json={})
        assert resp.status_code == 409
        assert side_effects == []

        turn1_gate.set()
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 1, timeout=10)
    finally:
        await actors.shutdown()


async def test_delete_from_here_preserves_unclaimed_queued_followups(client, db_session, claude_slug):
    """S8: Deleting/editing from a transcript item keeps unmaterialized queued follow-ups created later."""
    chat_id = await _make_chat(db_session, claude_slug)
    async with db_session() as session:
        item1 = ChatItem(chat_id=chat_id, item_type="user_message", message_text="First")
        item2 = ChatItem(chat_id=chat_id, item_type="user_message", message_text="Second")
        session.add_all([item1, item2])
        await session.commit()
        await session.refresh(item1)
        item1_id = item1.id

        # Unmaterialized follow-up added after item1/item2 (e.g. while agent was running/stopped).
        followup = inputs.new(chat_id, "followup", "f-keep", {"message_text": "Keep me in queue"})
        followup.state = "held"
        session.add(followup)
        await session.commit()

    resp = await client.post(f"/api/chats/{chat_id}/items/{item1_id}/delete-from-here")
    assert resp.status_code == 200

    q_resp = await client.get(f"/api/chats/{chat_id}/queue")
    assert q_resp.status_code == 200
    assert [i["id"] for i in q_resp.json()["items"]] == ["f-keep"]


async def test_restart_stop_locked_failure_cleans_up_barrier_and_reservation(
    client, db_session, claude_slug, tmp_path, monkeypatch
):
    """S1: An exception inside _stop_locked() must still release _restarting and _reserved_uid."""
    from core.profile_context import get_current_profile

    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug)
    try:
        await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": "Turn 1"})
        await asyncio.wait_for(driver.started_event(1).wait(), timeout=10)

        q_resp = await client.post(
            f"/api/chats/{chat_id}/queue",
            json={"mode": "queue", "message_text": "Queued item to retry"},
        )
        uid = q_resp.json()["item"]["id"]

        actor = actors.get(get_current_profile(), chat_id)
        assert actor is not None

        async def boom(**kwargs):
            raise RuntimeError("simulated _stop_locked failure")

        monkeypatch.setattr(actor, "_stop_locked", boom)
        with pytest.raises(RuntimeError, match="simulated _stop_locked failure"):
            await actor.restart(input_uid=uid)

        # Barrier and reservation must both be cleared so the item stays editable/reusable.
        assert actor._restarting is False
        assert actor._reserved_uid is None
        patch_resp = await client.patch(
            f"/api/chats/{chat_id}/queue/{uid}",
            json={"message_text": "Still editable after failed restart"},
        )
        assert patch_resp.status_code == 200

        turn1_gate.set()
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 1, timeout=10)
    finally:
        await actors.shutdown()


async def test_queue_recall_state_and_check_ids_reconciliation(
    client, db_session, claude_slug, tmp_path, monkeypatch
):
    """S12: DELETE?recall=1 persists state='recalled' (+ recall_token + WS recalled_id) and GET /queue?check_ids reports definitive states."""
    broadcasts = Broadcasts()
    driver = ScriptedDriver()
    turn1_gate = driver.gate(1)
    driver.install(monkeypatch, tmp_path, broadcasts)

    chat_id = await _make_chat(db_session, claude_slug)
    try:
        await client.post(f"/api/chats/{chat_id}/items", json={"item_type": "user_message", "message_text": "Turn 1"})
        await asyncio.wait_for(driver.started_event(1).wait(), timeout=10)

        r1 = await client.post(f"/api/chats/{chat_id}/queue", json={"mode": "queue", "message_text": "Will recall"})
        r2 = await client.post(f"/api/chats/{chat_id}/queue", json={"mode": "queue", "message_text": "Will drop"})
        r3 = await client.post(f"/api/chats/{chat_id}/queue", json={"mode": "queue", "message_text": "Will consume"})
        uid_recall = r1.json()["item"]["id"]
        uid_drop = r2.json()["item"]["id"]
        uid_consume = r3.json()["item"]["id"]

        # Before deletion, check_ids reports queued for all three and missing for unknown.
        pre = await client.get(
            f"/api/chats/{chat_id}/queue",
            params={"check_ids": f"{uid_recall},{uid_drop},{uid_consume},no-such-uid"},
        )
        assert pre.status_code == 200
        assert pre.json()["item_states"] == {
            uid_recall: {"state": "queued"},
            uid_drop: {"state": "queued"},
            uid_consume: {"state": "queued"},
            "no-such-uid": {"state": "missing"},
        }

        # Recall with recall=1 and recall_token -> state='recalled' and WS includes recalled_id + recall_token.
        del_recall = await client.delete(
            f"/api/chats/{chat_id}/queue/{uid_recall}",
            params={"recall": "1", "recall_token": "tok-abc"},
        )
        assert del_recall.status_code == 200
        assert del_recall.json()["recalled"] is True
        ws_events = broadcasts.of("chat_queue_updated", chat_id)
        assert ws_events[-1].get("recalled_id") == uid_recall
        assert ws_events[-1].get("recall_token") == "tok-abc"

        # Regular delete (without recall=1) -> state='dropped' and WS omits recalled_id.
        del_drop = await client.delete(f"/api/chats/{chat_id}/queue/{uid_drop}")
        assert del_drop.status_code == 200
        assert del_drop.json()["recalled"] is False
        ws_events = broadcasts.of("chat_queue_updated", chat_id)
        assert "recalled_id" not in ws_events[-1]

        assert del_recall.json()["deleted"]["text"] == "Will recall"
        async with db_session() as session:
            payloads = dict((await session.execute(select(RuntimeInput.input_uid, RuntimeInput.payload).where(
                RuntimeInput.chat_id == chat_id, RuntimeInput.input_uid.in_([uid_recall, uid_drop])))).all())
            assert json.loads(payloads[uid_recall]) == {"_recall_token": "tok-abc"}
            assert json.loads(payloads[uid_drop]) == {}

        # Let turn 1 finish and drain uid_consume so it becomes consumed.
        turn1_gate.set()
        await broadcasts.wait(lambda: len(broadcasts.of("agent_stopped", chat_id)) >= 2, timeout=10)

        post = await client.get(
            f"/api/chats/{chat_id}/queue",
            params={"check_ids": f"{uid_recall},{uid_drop},{uid_consume},no-such-uid"},
        )
        assert post.status_code == 200
        assert post.json()["item_states"] == {
            uid_recall: {"state": "recalled", "recall_token": "tok-abc"},
            uid_drop: {"state": "dropped"},
            uid_consume: {"state": "consumed"},
            "no-such-uid": {"state": "missing"},
        }
    finally:
        await actors.shutdown()
