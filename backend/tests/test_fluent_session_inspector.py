"""Tests for Fluent Developer Mode session inspection, trace recording, and fork telemetry."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from agent_runtime import forks, scoped
from core.profile_context import ProfileScope
from database import Base, Chat, ChatItem, Database, RuntimeSession
from llm_resolver import LLMUnavailableError
from prompt_programs import session as fluent_session
from routes import prompt_programs as prompt_programs_routes


def _prompt_programs_app() -> FastAPI:
    app = FastAPI()
    app.include_router(prompt_programs_routes.router)
    return app


@pytest.fixture(autouse=True)
def _clean_fluent_session_state():
    fluent_session.reset()
    yield
    fluent_session.reset()


@pytest.fixture
async def multi_profile_dbs(tmp_path, monkeypatch):
    """Two real SQLite databases wired into get_database_registry for profile-isolation tests."""
    db_a = Database(str(tmp_path / "profile_a.db"))
    db_b = Database(str(tmp_path / "profile_b.db"))
    for db in (db_a, db_b):
        async with db.async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    dbs = {"profile-a": db_a, "profile-b": db_b, "default": db_a}

    registry = SimpleNamespace(get_database=lambda pid: dbs[pid])
    monkeypatch.setattr("database_registry.get_database_registry", lambda: registry)
    yield dbs
    await db_a.async_engine.dispose()
    await db_b.async_engine.dispose()


class TestFluentSessionTraceRecording:
    async def test_records_parent_turns_forks_and_errors_without_image_blobs(self, monkeypatch):
        """ask_parent and ask_forked record structured telemetry, fork modes, errors, and never store image bytes."""
        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 101

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            return scoped.TurnResult(
                chat_id=chat_id,
                outcome="completed",
                text=f"parent-reply:{len(text)}",
                driver="claude",
                model="claude-sonnet-4-6",
            )

        fork_responses = iter([
            scoped.TurnResult(
                chat_id=101,
                outcome="completed",
                text='{"value":"sunny alley"}',
                forked=True,
                driver="claude",
                model="claude-sonnet-4-6",
                fork_mode="native_fork",
                fork_reason=None,
                parent_turn_count=2,
            ),
            scoped.TurnResult(
                chat_id=101,
                outcome="completed",
                text="A vivid sunlit alley in warm evening light.",
                forked=False,
                driver="claude",
                model="claude-sonnet-4-6",
                fork_mode="seeded_fallback",
                fork_reason="parent_busy",
                parent_turn_count=2,
            ),
        ])

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            try:
                return next(fork_responses)
            except StopIteration:
                raise scoped.TurnFailed(scoped.TurnResult(
                    chat_id=chat_id,
                    outcome="error",
                    error="upstream overloaded",
                    error_code="llm_unavailable",
                    forked=False,
                    driver="claude",
                    model="claude-sonnet-4-6",
                    fork_mode="seeded_fallback",
                    fork_reason="missing_transcript",
                    parent_turn_count=2,
                ))

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)
        # Ensure DB is not consulted so pure in-memory fallback is also exercised
        monkeypatch.setattr("database_registry.get_database_registry", lambda: (_ for _ in ()).throw(RuntimeError("no db")))

        with fluent_session.trace_call("slot_read", "Read slot #1: sunlit street"):
            await fluent_session.ask_parent(
                "tab-trace-1",
                [
                    {"role": "system", "content": "Read the slot."},
                    {"role": "user", "content": "A <sunlit street> at dusk"},
                ],
                profile_id="p1",
            )

        with fluent_session.trace_call("ages_check", "Check subject ages"):
            await fluent_session.ask_parent(
                "tab-trace-1",
                [{"role": "user", "content": "Check subject ages"}],
                profile_id="p1",
            )

        # Fork 1: native fork with an attached base64 image (must record image_count=1, never base64 payload)
        secret_b64 = "SUPER_SECRET_BASE64_IMAGE_BLOB_XYZ"
        with fluent_session.trace_call("variant_write", "Write variants (first): sunlit street"):
            await fluent_session.ask_forked(
                "tab-trace-1",
                [
                    {"role": "system", "content": "Write variants as JSONL."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Write 5 variants"},
                            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{secret_b64}"}},
                        ],
                    },
                ],
                profile_id="p1",
            )

        # Fork 2: seeded fallback due to parent_busy
        with fluent_session.trace_call("finalize_improve", "Improve prompt (fill)"):
            await fluent_session.ask_forked(
                "tab-trace-1",
                [{"role": "user", "content": "Improve this prompt"}],
                profile_id="p1",
            )

        # Fork 3: failed fork
        with pytest.raises(LLMUnavailableError):
            with fluent_session.trace_call("finalize_ideogram_json", "Convert to Ideogram JSON"):
                await fluent_session.ask_forked(
                    "tab-trace-1",
                    [{"role": "user", "content": "Convert to Ideogram JSON"}],
                    profile_id="p1",
                )

        inspected = await fluent_session.inspect_scope("tab-trace-1", profile_id="p1")
        assert inspected["scope_key"] == "tab-trace-1"
        assert inspected["profile_id"] == "p1"
        assert inspected["system_prompt"] == fluent_session.system_prompt()
        assert inspected["live_chat_id"] == 101
        assert inspected["live_session_id"] == "chat:101"
        assert len(inspected["sessions"]) == 1

        sess = inspected["sessions"][0]
        assert sess["chat_id"] == 101
        assert sess["status"] == "live"
        assert sess["parent_count"] == 2
        assert sess["fork_count"] == 3
        assert sess["error_count"] == 1
        assert sess["driver"] == "claude"
        assert sess["model"] == "claude-sonnet-4-6"

        calls = sess["calls"]
        assert [c["op"] for c in calls] == [
            "slot_read",
            "ages_check",
            "variant_write",
            "finalize_improve",
            "finalize_ideogram_json",
        ]
        assert calls[0]["turn_index"] == 1
        assert calls[0]["request_system"] == "Read the slot."
        assert calls[0]["request_text"] == "A <sunlit street> at dusk"
        assert calls[1]["turn_index"] == 2

        # Fork 1: native_fork, image_count=1, zero base64 leakage
        f1 = calls[2]
        assert f1["kind"] == "fork"
        assert f1["parent_turn_index"] == 2
        assert f1["forked"] is True
        assert f1["fork_mode"] == "native_fork"
        assert f1["fork_reason"] is None
        assert f1["image_count"] == 1
        assert secret_b64 not in str(inspected)

        # Fork 2: seeded_fallback with parent_busy reason
        f2 = calls[3]
        assert f2["fork_mode"] == "seeded_fallback"
        assert f2["fork_reason"] == "parent_busy"
        assert f2["parent_turn_index"] == 2

        # Fork 3: error recorded
        f3 = calls[4]
        assert f3["status"] == "error"
        assert f3["error"] == "upstream overloaded"
        assert f3["error_code"] == "llm_unavailable"
        assert f3["fork_reason"] == "missing_transcript"


class TestFluentSessionInspectorWithDatabase:
    async def test_session_breakdown_across_end_session_preserves_ended_and_live_forks(
        self, multi_profile_dbs, monkeypatch,
    ):
        """Ending a Fluent session (Remix/reset) keeps the ended session + its forks visible beside the new live session."""
        db = multi_profile_dbs["profile-a"]
        next_chat_id = iter([10, 20])
        active_chat_id: Dict[str, int] = {}

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            if key not in active_chat_id:
                cid = next(next_chat_id)
                async with db.async_session_maker() as s:
                    s.add(Chat(id=cid, name=f"fluent-{cid}", scope_kind=kind_name, scope_key=key))
                    s.add(RuntimeSession(
                        chat_id=cid, driver="claude", model="claude-sonnet-4-6",
                        vendor_session_id=f"vs-{cid}", state="active",
                    ))
                    await s.commit()
                active_chat_id[key] = cid
            return active_chat_id[key]

        async def fake_end_key(profile_id, kind_name, key):
            cid = active_chat_id.pop(key, None)
            if cid is None:
                return False
            async with db.async_session_maker() as s:
                chat = await s.get(Chat, cid)
                chat.deleted_at = datetime.utcnow()
                await s.commit()
            return True

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            async with db.async_session_maker() as s:
                u = ChatItem(chat_id=chat_id, item_type="user_message", message_text=text)
                s.add(u)
                await s.flush()
                uid = u.id
                s.add(ChatItem(chat_id=chat_id, item_type="assistant_message", message_text=f"reply-for-{chat_id}"))
                await s.commit()
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text=f"reply-for-{chat_id}",
                driver="claude", model="claude-sonnet-4-6", user_item_id=uid,
            )

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text=f"fork-for-{chat_id}",
                forked=True, driver="claude", model="claude-sonnet-4-6",
                fork_mode="native_fork", parent_turn_count=1,
            )

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)

        # Session #1 (chat 10): 1 parent + 1 fork, then end_session
        with fluent_session.trace_call("slot_read", "Read slot #1: red car"):
            await fluent_session.ask_parent("tab-multi", [{"role": "user", "content": "A <red car>"}], profile_id="profile-a")
        with fluent_session.trace_call("variant_write", "Write variants: red car"):
            await fluent_session.ask_forked("tab-multi", [{"role": "user", "content": "Variants for red car"}], profile_id="profile-a")

        ended = await fluent_session.end_session("tab-multi", profile_id="profile-a")
        assert ended is True

        # Session #2 (chat 20): 1 parent + 1 fork (live)
        with fluent_session.trace_call("slot_read", "Read slot #1: blue bike"):
            await fluent_session.ask_parent("tab-multi", [{"role": "user", "content": "A <blue bike>"}], profile_id="profile-a")
        with fluent_session.trace_call("finalize_improve", "Improve prompt (fill)"):
            await fluent_session.ask_forked("tab-multi", [{"role": "user", "content": "Improve blue bike"}], profile_id="profile-a")

        inspected = await fluent_session.inspect_scope("tab-multi", profile_id="profile-a")
        assert inspected["live_chat_id"] == 20
        assert inspected["live_session_id"] == "chat:20"
        assert [s["chat_id"] for s in inspected["sessions"]] == [20, 10]

        live_sess, ended_sess = inspected["sessions"]
        assert live_sess["status"] == "live"
        assert live_sess["parent_count"] == 1
        assert live_sess["fork_count"] == 1
        assert live_sess["runtime_sessions"][0]["vendor_session_id"] == "vs-20"
        assert [c["op"] for c in live_sess["calls"]] == ["slot_read", "finalize_improve"]
        assert live_sess["calls"][0]["source"] == "memory+db"

        assert ended_sess["status"] == "ended"
        assert ended_sess["ended_at"] is not None
        assert ended_sess["parent_count"] == 1
        assert ended_sess["fork_count"] == 1
        assert ended_sess["runtime_sessions"][0]["vendor_session_id"] == "vs-10"
        assert [c["op"] for c in ended_sess["calls"]] == ["slot_read", "variant_write"]

    async def test_db_fallback_reconstructs_parent_turns_after_restart_and_continues_numbering(
        self, multi_profile_dbs, monkeypatch,
    ):
        """After clearing in-memory traces (restart), DB history reconstructs parent turns and new turns continue numbering."""
        db = multi_profile_dbs["profile-a"]
        base_t = datetime(2026, 12, 6, 12, 0, 0)
        async with db.async_session_maker() as s:
            s.add(Chat(id=55, name="fluent-55", scope_kind="fluent", scope_key="tab-restart", created_at=base_t))
            s.add(RuntimeSession(
                chat_id=55, driver="pydantic_ai", model="openrouter/gemini-flash",
                vendor_session_id=None, state="active", created_at=base_t,
            ))
            s.add(ChatItem(
                chat_id=55, item_type="user_message",
                message_text="[Task Instructions]\nRead <slot> meaning.\n\nA <coastal town>",
                created_at=base_t + timedelta(seconds=1),
            ))
            s.add(ChatItem(
                chat_id=55, item_type="assistant_message",
                message_text='{"kind":"place"}',
                created_at=base_t + timedelta(seconds=2),
            ))
            s.add(ChatItem(
                chat_id=55, item_type="user_message",
                message_text="Check subject_ages for minors",
                created_at=base_t + timedelta(seconds=3),
            ))
            s.add(ChatItem(
                chat_id=55, item_type="assistant_message",
                message_text='{"ages":[]}',
                created_at=base_t + timedelta(seconds=4),
            ))
            await s.commit()

        # Simulate backend restart: in-memory trace store is completely empty
        fluent_session.reset()

        inspected = await fluent_session.inspect_scope("tab-restart", profile_id="profile-a")
        assert len(inspected["sessions"]) == 1
        sess = inspected["sessions"][0]
        assert sess["chat_id"] == 55
        assert sess["status"] == "live"
        assert sess["has_reconstructed_turns"] is True
        assert sess["parent_count"] == 2
        assert sess["fork_count"] == 0
        assert sess["driver"] == "pydantic_ai"
        assert sess["model"] == "openrouter/gemini-flash"
        assert [c["turn_index"] for c in sess["calls"]] == [1, 2]
        assert [c["source"] for c in sess["calls"]] == ["db", "db"]
        assert sess["calls"][0]["op"] == "slot_read"
        assert sess["calls"][1]["op"] == "ages_check"
        assert sess["calls"][0]["duration_ms"] == 1000

        # Check S5: after a restart with a model switch, DB-reconstructed turns leave per-turn driver/model unset
        assert sess["calls"][0]["driver"] is None
        assert sess["calls"][0]["model"] is None
        assert sess["calls"][1]["driver"] is None
        assert sess["calls"][1]["model"] is None

        # Now run a 3rd parent turn after restart: turn_index must be 3 (no collision with DB turns 1 & 2)
        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 55

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            async with db.async_session_maker() as s:
                u = ChatItem(chat_id=chat_id, item_type="user_message", message_text=text)
                s.add(u)
                await s.flush()
                uid = u.id
                s.add(ChatItem(chat_id=chat_id, item_type="assistant_message", message_text='{"phrases":[]}'))
                await s.commit()
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text='{"phrases":[]}',
                driver="pydantic_ai", model="openrouter/gemini-flash", user_item_id=uid,
            )

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        with fluent_session.trace_call("suggest_slots", "Suggest slots"):
            await fluent_session.ask_parent("tab-restart", [{"role": "user", "content": "Suggest slots"}], profile_id="profile-a")

        after = await fluent_session.inspect_scope("tab-restart", profile_id="profile-a")
        calls_after = after["sessions"][0]["calls"]
        assert [c["turn_index"] for c in calls_after] == [1, 2, 3]
        assert [c["source"] for c in calls_after] == ["db", "db", "memory+db"]
        assert calls_after[2]["op"] == "suggest_slots"
        assert calls_after[2]["driver"] == "pydantic_ai"
        assert calls_after[2]["model"] == "openrouter/gemini-flash"

    async def test_fork_anchor_resolves_against_displayed_timeline_when_earlier_turn_dropped(
        self, multi_profile_dbs, monkeypatch,
    ):
        """S1: if T1 was dropped from fork prefix and T2 succeeded, a fork anchored on T2's ChatItem.id displays under T2."""
        db = multi_profile_dbs["profile-a"]
        base_t = datetime(2026, 12, 6, 12, 0, 0)
        async with db.async_session_maker() as s:
            s.add(Chat(id=77, name="fluent-77", scope_kind="fluent", scope_key="tab-anchor", created_at=base_t))
            t1 = ChatItem(id=101, chat_id=77, item_type="user_message", message_text="Dropped T1", created_at=base_t + timedelta(seconds=1))
            t2 = ChatItem(id=102, chat_id=77, item_type="user_message", message_text="Succeeded T2", created_at=base_t + timedelta(seconds=2))
            r2 = ChatItem(id=103, chat_id=77, item_type="assistant_message", message_text="OK T2", created_at=base_t + timedelta(seconds=3))
            s.add_all([t1, t2, r2])
            await s.commit()

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 77

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            # Only 1 user_message was included in prior_items (T1 was excluded), whose ChatItem.id is 102 (T2).
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text="fork reply",
                forked=True, driver="claude", model="claude-sonnet-4-6",
                fork_mode="native_fork", parent_turn_count=1,
                parent_anchor_item_id=102, vendor_session_id="claude-fork-ephemeral-9",
            )

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)

        await fluent_session.ask_forked("tab-anchor", [{"role": "user", "content": "Fork off T2"}], profile_id="profile-a")
        inspected = await fluent_session.inspect_scope("tab-anchor", profile_id="profile-a")
        forks_out = [c for c in inspected["sessions"][0]["calls"] if c["kind"] == "fork"]
        assert len(forks_out) == 1
        assert forks_out[0]["parent_turn_index"] == 2
        assert forks_out[0]["vendor_session_id"] == "claude-fork-ephemeral-9"

    async def test_failed_parent_before_db_insert_does_not_merge_with_next_turn(
        self, multi_profile_dbs, monkeypatch,
    ):
        """S1: a first parent attempt that fails before inserting a ChatItem stays separate from the second turn's DB row."""
        db = multi_profile_dbs["profile-a"]
        async with db.async_session_maker() as s:
            s.add(Chat(id=78, name="fluent-78", scope_kind="fluent", scope_key="tab-pre-insert"))
            await s.commit()

        attempts = 0
        persisted_item_id: Optional[int] = None

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 78

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            nonlocal attempts, persisted_item_id
            attempts += 1
            if attempts == 1:
                raise scoped.TurnFailed(scoped.TurnResult(
                    chat_id=chat_id, outcome="error", error="No model configured.", error_code="not_configured",
                ))
            async with db.async_session_maker() as s:
                user_item = ChatItem(chat_id=chat_id, item_type="user_message", message_text=text)
                s.add(user_item)
                await s.flush()
                persisted_item_id = user_item.id
                s.add(ChatItem(chat_id=chat_id, item_type="assistant_message", message_text="second reply"))
                await s.commit()
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text="second reply",
                driver="claude", model="claude-sonnet-4-6", user_item_id=persisted_item_id,
            )

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text="fork off second",
                forked=True, driver="claude", model="claude-sonnet-4-6",
                fork_mode="native_fork", parent_turn_count=1, parent_anchor_item_id=persisted_item_id,
            )

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)

        with pytest.raises(Exception):
            await fluent_session.ask_parent("tab-pre-insert", [{"role": "user", "content": "first attempt"}], profile_id="profile-a")
        await fluent_session.ask_parent("tab-pre-insert", [{"role": "user", "content": "second attempt"}], profile_id="profile-a")
        await fluent_session.ask_forked("tab-pre-insert", [{"role": "user", "content": "fork call"}], profile_id="profile-a")

        inspected = await fluent_session.inspect_scope("tab-pre-insert", profile_id="profile-a")
        calls = inspected["sessions"][0]["calls"]
        parents = [c for c in calls if c["kind"] == "parent"]
        forks_out = [c for c in calls if c["kind"] == "fork"]
        assert len(parents) == 2
        failed_p = next(c for c in parents if c["status"] == "error")
        ok_p = next(c for c in parents if c["status"] == "completed")
        assert failed_p["turn_index"] is None
        assert failed_p["source"] == "memory"
        assert ok_p["turn_index"] == 1
        assert ok_p["source"] == "memory+db"
        assert ok_p["request_text"] == "second attempt"
        assert forks_out[0]["parent_turn_index"] == 1

    async def test_db_reconstructed_turn_without_reply_or_error_is_unknown(self, multi_profile_dbs):
        """S8: a persisted user_message with no assistant_message or error row is labeled 'unknown', not 'completed'."""
        db = multi_profile_dbs["profile-a"]
        base_t = datetime(2026, 12, 6, 12, 0, 0)
        async with db.async_session_maker() as s:
            s.add(Chat(id=79, name="fluent-79", scope_kind="fluent", scope_key="tab-interrupted", created_at=base_t))
            s.add(ChatItem(chat_id=79, item_type="user_message", message_text="Interrupted turn", created_at=base_t))
            await s.commit()

        inspected = await fluent_session.inspect_scope("tab-interrupted", profile_id="profile-a")
        call = inspected["sessions"][0]["calls"][0]
        assert call["status"] == "unknown"
        assert call["source"] == "db"

    async def test_stale_calls_attributed_to_expected_session_and_limit_sessions_enforced(
        self, multi_profile_dbs, monkeypatch,
    ):
        """S9 & S10: stale calls attach to expected chat A (not replacement B), and limit_sessions caps merged chat sessions."""
        db = multi_profile_dbs["profile-a"]
        async with db.async_session_maker() as s:
            s.add_all([
                Chat(id=10, name="c10", scope_kind="fluent", scope_key="tab-lim", deleted_at=datetime(2026, 12, 6, 10, 0)),
                Chat(id=20, name="c20", scope_kind="fluent", scope_key="tab-lim", deleted_at=datetime(2026, 12, 6, 11, 0)),
                Chat(id=30, name="c30", scope_kind="fluent", scope_key="tab-lim"),
            ])
            await s.commit()

        # Simulate stale parent & fork expecting chat:10 while chat_for returns replacement chat 30
        async def fake_chat_for(profile_id, kind_name, key):
            return 30

        async def fake_live_session_id(key, *, profile_id=None, project_id=None, create=False):
            return "chat:10"

        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)

        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_parent("tab-lim", [{"role": "user", "content": "stale parent"}], profile_id="profile-a", expected_session_id="chat:10")
        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_forked("tab-lim", [{"role": "user", "content": "stale fork"}], profile_id="profile-a", expected_session_id="chat:10")

        # Also add a pre-session (chat_id=None) stale call
        fluent_session._append_trace_entry(
            "profile-a", "tab-lim",
            fluent_session._make_trace_entry(
                kind="parent", chat_id=None, op="slot_read", label="Pre-session",
                request_system=None, request_text="pre", image_count=0,
                status="stale", error="ended before open", error_code="stale_session",
            ),
        )

        # Full inspection shows stale calls under chat 10 (NOT chat 30)
        full = await fluent_session.inspect_scope("tab-lim", profile_id="profile-a", limit_sessions=10)
        by_id = {s["chat_id"]: s for s in full["sessions"]}
        assert len(by_id[10]["calls"]) == 2
        assert all(c["status"] == "stale" for c in by_id[10]["calls"])
        assert by_id[30]["calls"] == []

        # With limit_sessions=2, chat 10 (older) is NOT re-appended from memory; only chats [30, 20] + unassigned bucket remain
        limited = await fluent_session.inspect_scope("tab-lim", profile_id="profile-a", limit_sessions=2)
        assert [s["chat_id"] for s in limited["sessions"]] == [30, 20, None]

    async def test_inspect_scope_is_strictly_read_only(self, multi_profile_dbs):
        """Inspecting a brand-new scope never creates a Chat row in the database."""
        db = multi_profile_dbs["profile-a"]
        inspected = await fluent_session.inspect_scope("never-opened-tab", profile_id="profile-a")
        assert inspected["live_chat_id"] is None
        assert inspected["live_session_id"] is None
        assert inspected["sessions"] == []

        async with db.async_session_maker() as s:
            rows = (await s.execute(select(Chat))).scalars().all()
        assert rows == []

    async def test_session_trace_route_enforces_profile_isolation_and_validation(
        self, multi_profile_dbs, monkeypatch,
    ):
        """GET /api/prompt-programs/session-trace isolates profiles sharing the same scope_key and validates input."""
        db_a = multi_profile_dbs["profile-a"]
        db_b = multi_profile_dbs["profile-b"]

        async with db_a.async_session_maker() as s:
            s.add(Chat(id=1, name="a-chat", scope_kind="fluent", scope_key="shared-tab"))
            s.add(ChatItem(chat_id=1, item_type="user_message", message_text="profile-a secret prompt"))
            s.add(ChatItem(chat_id=1, item_type="assistant_message", message_text="profile-a reply"))
            await s.commit()

        async with db_b.async_session_maker() as s:
            s.add(Chat(id=2, name="b-chat", scope_kind="fluent", scope_key="shared-tab"))
            s.add(ChatItem(chat_id=2, item_type="user_message", message_text="profile-b secret prompt"))
            s.add(ChatItem(chat_id=2, item_type="assistant_message", message_text="profile-b reply"))
            await s.commit()

        app = _prompt_programs_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Whitespace-only scope_key rejected with 400
            bad = await client.get("/api/prompt-programs/session-trace", params={"scope_key": "   "})
            assert bad.status_code == 400

            with ProfileScope("profile-a"):
                resp_a = await client.get("/api/prompt-programs/session-trace", params={"scope_key": "shared-tab"})
            assert resp_a.status_code == 200
            data_a = resp_a.json()
            assert data_a["profile_id"] == "profile-a"
            assert [s["chat_id"] for s in data_a["sessions"]] == [1]
            assert "profile-a secret prompt" in data_a["sessions"][0]["calls"][0]["request_text"]
            assert "profile-b" not in str(data_a)

            with ProfileScope("profile-b"):
                resp_b = await client.get("/api/prompt-programs/session-trace", params={"scope_key": "shared-tab"})
            assert resp_b.status_code == 200
            data_b = resp_b.json()
            assert data_b["profile_id"] == "profile-b"
            assert [s["chat_id"] for s in data_b["sessions"]] == [2]
            assert "profile-b secret prompt" in data_b["sessions"][0]["calls"][0]["request_text"]
            assert "profile-a" not in str(data_b)


class TestTraceSanitizationAndTimeouts:
    async def test_redacts_echoed_base64_image_payloads_in_errors_and_responses(self, monkeypatch):
        """S2: provider errors/responses echoing data URLs, ACP type:image, or Claude JSON (any key order) never store raw base64."""
        secret_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ" + ("A" * 64)
        acp_payload = f'{{"type": "image", "mimeType": "image/jpeg", "data": "{secret_b64}"}}'
        claude_reversed = f'{{"data": "{secret_b64}", "media_type": "image/png", "type": "base64"}}'

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 88

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            raise scoped.TurnFailed(scoped.TurnResult(
                chat_id=chat_id, outcome="error",
                error=f"Invalid image: data:image/png;base64,{secret_b64} and ACP {acp_payload}",
                error_code="llm_unavailable",
            ))

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed",
                text=f"Echoed data:image/jpeg;base64,{secret_b64} and Claude {claude_reversed}",
                forked=True, fork_mode="prefix_snapshot", parent_turn_count=1,
            )

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)

        with pytest.raises(Exception):
            await fluent_session.ask_parent("tab-redact", [{"role": "user", "content": "hi"}], profile_id="p1")
        await fluent_session.ask_forked("tab-redact", [{"role": "user", "content": "fork"}], profile_id="p1")

        inspected = await fluent_session.inspect_scope("tab-redact", profile_id="p1")
        assert secret_b64 not in str(inspected)
        calls = inspected["sessions"][0]["calls"]
        assert "data:image/png;base64,[redacted-base64]" in calls[0]["error"]
        assert '"data": "[redacted-base64]"' in calls[0]["error"]
        assert "data:image/jpeg;base64,[redacted-base64]" in calls[1]["response_text"]
        assert '"data": "[redacted-base64]"' in calls[1]["response_text"]

    async def test_parent_timeout_recorded_as_timeout_with_readable_message(self, monkeypatch):
        """S3 & S7: bare TimeoutError or slow turn hitting deadline records status='timeout' (never 'canceled')."""
        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 89

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            await asyncio.sleep(5)
            return scoped.TurnResult(chat_id=chat_id, outcome="completed", text="late")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        with pytest.raises(asyncio.TimeoutError):
            await fluent_session.ask_parent("tab-timeout", [{"role": "user", "content": "slow"}], profile_id="p1", timeout=0.05)

        inspected = await fluent_session.inspect_scope("tab-timeout", profile_id="p1")
        call = inspected["sessions"][0]["calls"][0]
        assert call["status"] == "timeout"
        assert call["error_code"] == "timeout"
        assert "timed out" in call["error"].lower()

    async def test_element_resolver_deadline_records_timeout_not_canceled(self, monkeypatch):
        """S7: elements.resolver._judge deadline is enforced inside ask_parent so traces record 'timeout'."""
        from elements import resolver as elem_resolver

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 95

        async def fake_chat_for(profile_id, kind_name, key):
            return 95

        async def slow_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            await asyncio.sleep(5)
            return scoped.TurnResult(chat_id=chat_id, outcome="completed", text="{}")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_turn", slow_run_turn)

        info = elem_resolver.ToolInfo(tool_id="flux", max_ref_images=2)
        plan, ok = await elem_resolver._judge(
            elements=[], info=info, prompt="a cat", remaining=2,
            parameters={}, ov=elem_resolver.Overrides(), project_id=None,
            ask_model=None, timeout=0.05, scope_key="tab-elem-to", profile_id="p1",
        )
        assert ok is False
        inspected = await fluent_session.inspect_scope("tab-elem-to", profile_id="p1")
        call = inspected["sessions"][0]["calls"][0]
        assert call["op"] == "element_resolve"
        assert call["status"] == "timeout"
        assert call["error_code"] == "timeout"


class TestForkTelemetryMetadata:
    def test_finish_fork_result_propagates_telemetry_fields(self):
        res = forks._finish_fork_result(
            42,
            "done",
            None,
            [],
            forked=True,
            driver="claude",
            model="claude-sonnet-4-6",
            fork_mode="native_fork",
            fork_reason=None,
            parent_turn_count=3,
            parent_anchor_item_id=905,
            vendor_session_id="claude-fork-xyz",
        )
        assert res.chat_id == 42
        assert res.forked is True
        assert res.driver == "claude"
        assert res.model == "claude-sonnet-4-6"
        assert res.fork_mode == "native_fork"
        assert res.fork_reason is None
        assert res.parent_turn_count == 3
        assert res.parent_anchor_item_id == 905
        assert res.vendor_session_id == "claude-fork-xyz"


class TestInspectorRound3Regressions:
    async def test_live_and_canceled_parent_turn_merges_without_duplicates(self, multi_profile_dbs, monkeypatch):
        """S1: user_item_id is captured immediately on post_message commit, preventing live and post-cancel duplicates."""
        db_a = multi_profile_dbs["profile-a"]
        async with db_a.async_session_maker() as s:
            chat = Chat(name="fluent", scope_kind="fluent", scope_key="tab-live-cancel")
            s.add(chat)
            await s.commit()
            await s.refresh(chat)
            chat_id = chat.id

        committed = asyncio.Event()
        release_waiter = asyncio.Event()

        class _FakeWs:
            async def broadcast(self, *_a, **_kw):
                pass

        class _FakeActor:
            scope_kind = "fluent"

            def signal(self):
                committed.set()

        class _FakeActors:
            def get(self, _pid, _cid):
                return _FakeActor()

        monkeypatch.setattr(scoped, "_ws", lambda: _FakeWs())
        monkeypatch.setattr("agent_runtime.actor.actors", _FakeActors())

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return chat_id

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)

        task = asyncio.create_task(
            fluent_session.ask_parent(
                "tab-live-cancel",
                [{"role": "user", "content": "in-flight prompt"}],
                profile_id="profile-a",
                timeout=10.0,
            )
        )
        await asyncio.wait_for(committed.wait(), timeout=2.0)

        # Live inspection while turn is still running must merge DB row + running memory trace into 1 call.
        live = await fluent_session.inspect_scope("tab-live-cancel", profile_id="profile-a")
        live_calls = live["sessions"][0]["calls"]
        assert len(live_calls) == 1
        assert live_calls[0]["status"] == "running"
        assert live_calls[0]["source"] == "memory+db"
        assert isinstance(live_calls[0]["user_item_id"], int)

        # Cancel the running turn and inspect again: still 1 merged call, never a duplicate DB row.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        after = await fluent_session.inspect_scope("tab-live-cancel", profile_id="profile-a")
        after_calls = after["sessions"][0]["calls"]
        assert len(after_calls) == 1
        assert after_calls[0]["status"] == "canceled"
        assert after_calls[0]["source"] == "memory+db"
        assert after_calls[0]["user_item_id"] == live_calls[0]["user_item_id"]
        assert not release_waiter.is_set()

    async def test_inspect_scope_snapshots_memory_after_db_reads(self, multi_profile_dbs, monkeypatch):
        """S1: if a parent commits mid-inspect_scope DB query, memory snapshot after DB read still merges to 1 row."""
        db_a = multi_profile_dbs["profile-a"]
        async with db_a.async_session_maker() as s:
            chat = Chat(name="fluent", scope_kind="fluent", scope_key="tab-race-snap")
            s.add(chat)
            await s.commit()
            await s.refresh(chat)
            chat_id = chat.id

        # Simulate a running memory trace entry whose user_item_id isn't set YET when inspect_scope starts,
        # and then commits its DB row + sets user_item_id right before ChatItem query runs.
        entry = fluent_session._append_trace_entry(
            "profile-a",
            "tab-race-snap",
            fluent_session._make_trace_entry(
                kind="parent",
                chat_id=chat_id,
                op="prompt_read",
                label="Read prompt & slots",
                request_system=None,
                request_text="racy prompt",
                image_count=0,
                turn_index=1,
                status="running",
            ),
        )
        assert entry["user_item_id"] is None

        committed_once = False
        orig_maker = db_a.async_session_maker

        class _HookedSession:
            def __init__(self, inner):
                self._inner = inner

            async def __aenter__(self):
                self._ctx = await self._inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

            async def execute(self, stmt, *args, **kwargs):
                nonlocal committed_once
                if not committed_once and "chat_items" in str(stmt):
                    committed_once = True
                    async with orig_maker() as writer:
                        u = ChatItem(chat_id=chat_id, item_type="user_message", message_text="racy prompt")
                        writer.add(u)
                        await writer.commit()
                        await writer.refresh(u)
                        entry["user_item_id"] = u.id
                return await self._ctx.execute(stmt, *args, **kwargs)

        monkeypatch.setattr(db_a, "async_session_maker", lambda: _HookedSession(orig_maker()))

        inspected = await fluent_session.inspect_scope("tab-race-snap", profile_id="profile-a")
        calls = inspected["sessions"][0]["calls"]
        assert committed_once is True
        assert len(calls) == 1
        assert calls[0]["status"] == "running"
        assert calls[0]["source"] == "memory+db"
        assert calls[0]["user_item_id"] == entry["user_item_id"]

    def test_clip_trace_text_redacts_json_escaped_wrapped_and_truncated_data_first_images(self):
        """S2: JSON-escaped, wrapped multi-line, and truncated data-first image payloads are fully redacted."""
        seg1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
        seg2 = "CAYAAAAfFcSJAAAADUlEQVR42mP8z8BQ"
        seg3 = "DwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        secret = seg1 + seg2 + seg3
        short_secret = "Zm9vYmFyYmF6MTIz"

        samples = [
            # JSON-escaped ACP image object
            f'provider error: {{\\"type\\": \\"image\\", \\"mimeType\\": \\"image/png\\", \\"data\\": \\"{secret}\\"}}',
            # JSON-escaped Claude image object with data first
            f'provider error: {{\\"data\\": \\"{short_secret}\\", \\"media_type\\": \\"image/png\\", \\"type\\": \\"base64\\"}}',
            # JSON image payload wrapped with escaped \n segments (single-level and JSON-escaped)
            f'{{"type": "image", "mimeType": "image/png", "data": "{seg1}\\n{seg2}\\r\\n{seg3}"}}',
            f'provider error: {{\\"type\\": \\"image\\", \\"data\\": \\"{seg1}\\\\n{seg2}\\\\n{seg3}\\"}}',
            # Wrapped standalone/truncated Claude object with data first and escaped \n
            f'{{"data": "{seg1}\\n{seg2}\\n{seg3[:12]}',
            # Literal newline-wrapped data URL (LF, CRLF with spaces/tabs, space before CRLF, JSON-escaped \u0009)
            f'payload: data:image/png;base64,{seg1}\n{seg2}\n{seg3} trailing note',
            f'payload: data:image/png;base64,{seg1}\r\n    {seg2}\r\n\t{seg3} trailing note',
            f'payload: data:image/png;base64,{seg1} \r\n\\u0009{seg2} \r\n\t{seg3} trailing note',
            f'payload: data:image/png;base64,{seg1}\\r\\n    {seg2}\\r\\n\\u0009{seg3} trailing note',
            # CRLF + pre-CRLF space + indented/escaped-tab truncated data field
            f'{{"data": "{seg1}\r\n    {seg2}\r\n\t{seg3[:12]}',
            f'{{"data": "{seg1} \r\n\\u0009{seg2} \r\n\t{seg3[:12]}',
            f'{{"data": "{seg1}\\r\\n    {seg2}\\r\\n\\u0009{seg3[:12]}',
            # Truncated Claude nested object with data first inside source
            f'{{"type": "image", "source": {{"data": "{seg1}\\n{seg2}',
            # Truncated data-before-marker object without closing brace
            f'{{"data": "{short_secret}\\n{seg2}", "media_type": "image/p',
            # JSON-escaped data URL with escaped slash
            f'payload: data:image\\/png;base64,{secret}',
        ]
        for sample in samples:
            clipped = fluent_session._clip_trace_text(sample)
            assert clipped is not None
            assert seg1[:20] not in clipped, f"Leaked seg1 in: {clipped}"
            assert seg2[:20] not in clipped, f"Leaked seg2 in: {clipped}"
            assert seg3[:12] not in clipped, f"Leaked seg3 in: {clipped}"
            assert short_secret not in clipped, f"Leaked short_secret in: {clipped}"
            assert "[redacted-base64]" in clipped, f"Missing redaction marker in: {clipped}"
            if "trailing note" in sample:
                assert "trailing note" in clipped

        # S2: Consecutive data URIs on adjacent lines (padded and unpadded) must both redact,
        # and prose on the line after a padded payload must remain intact.
        consec_unpadded = f"data:image/png;base64,{seg1}\ndata:image/jpeg;base64,{seg2}"
        assert fluent_session._clip_trace_text(consec_unpadded) == (
            "data:image/png;base64,[redacted-base64]\ndata:image/jpeg;base64,[redacted-base64]"
        )
        consec_padded = f"data:image/png;base64,{seg3}\ndata:image/jpeg;base64,{seg2}"
        assert fluent_session._clip_trace_text(consec_padded) == (
            "data:image/png;base64,[redacted-base64]\ndata:image/jpeg;base64,[redacted-base64]"
        )
        consec_empty_first = f"data:image/png;base64,\ndata:image/jpeg;base64,{seg2}"
        assert fluent_session._clip_trace_text(consec_empty_first) == (
            "data:image/png;base64,\ndata:image/jpeg;base64,[redacted-base64]"
        )
        after_padded_prose = f"data:image/png;base64,{seg3}\nNextLineFirstWord stays intact"
        assert fluent_session._clip_trace_text(after_padded_prose) == (
            "data:image/png;base64,[redacted-base64]\nNextLineFirstWord stays intact"
        )

        # S14: Linear-time scaling on long runs of spaces/newlines and repeated ellipsis fields.
        t0 = time.monotonic()
        for pathological in (
            '{"data": "' + "\n" * 8000 + '!"}',
            '{"data": "' + " " * 8000 + '!"}',
            '{"data": "AAAAAAAA' + " " * 8000 + '!"}',
            '{"data": "AAAAAAAA\r\n' + " " * 8000 + '!"}',
            '{"data":"AAAAAAAA...!"}' * 4000,
        ):
            assert fluent_session._clip_trace_text(pathological) is not None
        assert (time.monotonic() - t0) < 0.25

        # Normal Fluent JSON responses (including long prose) must remain untouched.
        normal = '{"prompt": "a quiet alley", "data": "short note", "slots": []}'
        assert fluent_session._clip_trace_text(normal) == normal
        long_prose = '{"data": "this is a normal sentence with more than twenty four letters"}'
        assert fluent_session._clip_trace_text(long_prose) == long_prose

    async def test_execution_path_avoids_inspector_db_count_queries(self, monkeypatch):
        """S12: ask_parent and ask_forked never run inspector DB count queries on the execution path."""
        db_accessed = False

        def fail_if_db_accessed():
            nonlocal db_accessed
            db_accessed = True
            raise AssertionError("Execution path must not touch database_registry for inspector counts")

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 91

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            return scoped.TurnResult(chat_id=chat_id, outcome="completed", text="ok", user_item_id=701)

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            return scoped.TurnResult(
                chat_id=chat_id, outcome="completed", text="fork-ok",
                forked=True, fork_mode="native_fork", parent_turn_count=1, parent_anchor_item_id=701,
            )

        monkeypatch.setattr("database_registry.get_database_registry", fail_if_db_accessed)
        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)

        assert await fluent_session.ask_parent("tab-no-db-count", [{"role": "user", "content": "hi"}], profile_id="p1", timeout=0.5) == "ok"
        assert await fluent_session.ask_forked("tab-no-db-count", [{"role": "user", "content": "fork"}], profile_id="p1", timeout=0.5) == "fork-ok"
        assert db_accessed is False

    async def test_stale_call_with_none_or_mem_expectation_stays_in_unassigned_bucket(self, monkeypatch):
        """S9: stale calls expecting none:<N> or mem:<N> land in pre-session bucket, not replacement chat."""
        async def fake_chat_for(profile_id, kind_name, key):
            return 555

        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        fluent_session._fence_chat_id(("p1", "tab-s9"), 555)

        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_forked(
                "tab-s9",
                [{"role": "user", "content": "stale fork expecting none"}],
                profile_id="p1",
                expected_session_id="none:0",
            )

        async def fake_live_session_id(scope_key, *, profile_id=None, create=False):
            return "none:0"

        monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_parent(
                "tab-s9",
                [{"role": "user", "content": "stale parent expecting none"}],
                profile_id="p1",
                expected_session_id="none:0",
            )

        inspected = await fluent_session.inspect_scope("tab-s9", profile_id="p1")
        assert len(inspected["sessions"]) == 1
        bucket = inspected["sessions"][0]
        assert bucket["chat_id"] is None
        assert bucket["session_id"] == "unassigned"
        assert len(bucket["calls"]) == 2
        assert all(c["status"] == "stale" for c in bucket["calls"])

    async def test_reconstruct_db_turns_uses_persisted_source_item_id_and_handles_legacy_driver_anchor(self, multi_profile_dbs):
        """S11: Projection.text and errors.write persist source_item_id; legacy random driver_anchor.user_uuid still works."""
        from agent_runtime import errors as runtime_errors
        from agent_runtime.projection import Projection

        class _NoopWs:
            async def broadcast(self, *_a, **_kw):
                pass

        db_a = multi_profile_dbs["profile-a"]
        base_time = datetime(2026, 5, 1, 12, 0, 0)

        async with db_a.async_session_maker() as s:
            # Chat 1: overlapping turns written via real Projection.text / errors.write with source_item_id
            # AND random actor UUIDs in driver_anchor.user_uuid.
            chat_linked = Chat(name="linked", scope_kind="fluent", scope_key="tab-s11-linked")
            s.add(chat_linked)
            await s.flush()
            u1 = ChatItem(chat_id=chat_linked.id, item_type="user_message", message_text="turn 1", created_at=base_time)
            u2 = ChatItem(chat_id=chat_linked.id, item_type="user_message", message_text="turn 2", created_at=base_time + timedelta(seconds=1))
            s.add_all([u1, u2])
            await s.commit()
            await s.refresh(u1)
            await s.refresh(u2)

            proj = Projection(chat_linked.id, _NoopWs())
            # Late reply for turn 1 arrives AFTER turn 2's user_message, with random actor UUID + source_item_id=u1.id.
            await proj.text(
                s,
                "reply for turn 1",
                anchor="asst-1",
                session_id="sess-1",
                user_uid="random-actor-uuid-1",
                source_item_id=u1.id,
            )
            # Error for turn 2 with source_item_id=u2.id.
            await runtime_errors.write(
                s,
                _NoopWs(),
                chat_linked.id,
                runtime_errors.TurnError("harness_error", "turn 2 failed"),
                source_item_id=u2.id,
            )

            # Chat 2: single sequential legacy turn with random actor UUID in driver_anchor and NO source_item_id.
            chat_legacy = Chat(name="legacy", scope_kind="fluent", scope_key="tab-s11-legacy")
            s.add(chat_legacy)
            await s.flush()
            lu1 = ChatItem(chat_id=chat_legacy.id, item_type="user_message", message_text="legacy 1", created_at=base_time)
            la1 = ChatItem(
                chat_id=chat_legacy.id,
                item_type="assistant_message",
                message_text="legacy reply 1",
                item_metadata=json.dumps({"driver_anchor": {"user_uuid": "random-actor-uuid-legacy"}}),
                created_at=base_time + timedelta(seconds=1),
            )
            s.add_all([lu1, la1])

            # Chat 3: overlapping legacy turns WITHOUT source_item_id (ambiguous -> both stay unknown).
            chat_ambig = Chat(name="ambig", scope_kind="fluent", scope_key="tab-s11-ambig")
            s.add(chat_ambig)
            await s.flush()
            au1 = ChatItem(chat_id=chat_ambig.id, item_type="user_message", message_text="ambig 1", created_at=base_time)
            au2 = ChatItem(chat_id=chat_ambig.id, item_type="user_message", message_text="ambig 2", created_at=base_time + timedelta(seconds=1))
            aa1 = ChatItem(
                chat_id=chat_ambig.id,
                item_type="assistant_message",
                message_text="late unlinked reply",
                item_metadata=json.dumps({"driver_anchor": {"user_uuid": "random-actor-uuid-ambig"}}),
                created_at=base_time + timedelta(seconds=2),
            )
            s.add_all([au1, au2, aa1])
            await s.commit()

        linked_inspected = await fluent_session.inspect_scope("tab-s11-linked", profile_id="profile-a")
        linked_calls = linked_inspected["sessions"][0]["calls"]
        assert len(linked_calls) == 2
        assert linked_calls[0]["request_text"] == "turn 1"
        assert linked_calls[0]["status"] == "completed"
        assert linked_calls[0]["response_text"] == "reply for turn 1"
        assert linked_calls[1]["request_text"] == "turn 2"
        assert linked_calls[1]["status"] == "error"
        assert linked_calls[1]["error"] == "turn 2 failed"

        legacy_inspected = await fluent_session.inspect_scope("tab-s11-legacy", profile_id="profile-a")
        legacy_calls = legacy_inspected["sessions"][0]["calls"]
        assert len(legacy_calls) == 1
        assert legacy_calls[0]["status"] == "completed"
        assert legacy_calls[0]["response_text"] == "legacy reply 1"

        ambig_inspected = await fluent_session.inspect_scope("tab-s11-ambig", profile_id="profile-a")
        ambig_calls = ambig_inspected["sessions"][0]["calls"]
        assert len(ambig_calls) == 2
        assert ambig_calls[0]["status"] == "unknown"
        assert ambig_calls[0]["response_text"] is None
        assert ambig_calls[1]["status"] == "unknown"
        assert ambig_calls[1]["response_text"] is None

    async def test_parent_canceled_during_commit_merges_via_trace_call_id(self, multi_profile_dbs, monkeypatch):
        """S1: persisting trace_call_id in user_message metadata merges pre-resume and mid-commit cancel into 1 row."""
        db_a = multi_profile_dbs["profile-a"]
        async with db_a.async_session_maker() as s:
            chat = Chat(name="fluent", scope_kind="fluent", scope_key="tab-commit-cancel")
            s.add(chat)
            await s.commit()
            await s.refresh(chat)
            chat_id = chat.id

        orig_maker = db_a.async_session_maker
        commit_visible = asyncio.Event()
        allow_commit_return = asyncio.Event()
        intercepted_once = False

        class _CommitPauseSession:
            def __init__(self, inner):
                self._inner = inner

            async def __aenter__(self):
                self._ctx = await self._inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

            def __getattr__(self, name):
                return getattr(self._ctx, name)

            async def commit(self):
                nonlocal intercepted_once
                await self._ctx.commit()
                if not intercepted_once:
                    intercepted_once = True
                    commit_visible.set()
                    # Pause right after SQLite has committed, before post_message resumes.
                    await allow_commit_return.wait()

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return chat_id

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(db_a, "async_session_maker", lambda: _CommitPauseSession(orig_maker()))

        task = asyncio.create_task(
            fluent_session.ask_parent(
                "tab-commit-cancel",
                [{"role": "user", "content": "commit race prompt"}],
                profile_id="profile-a",
                timeout=10.0,
            )
        )
        await asyncio.wait_for(commit_visible.wait(), timeout=2.0)

        # Inspect while SQLite has already committed the row, BEFORE post_message resumes from commit().
        monkeypatch.setattr(db_a, "async_session_maker", orig_maker)
        during = await fluent_session.inspect_scope("tab-commit-cancel", profile_id="profile-a")
        during_calls = during["sessions"][0]["calls"]
        assert len(during_calls) == 1
        assert during_calls[0]["status"] == "running"
        assert during_calls[0]["source"] == "memory+db"
        assert during_calls[0]["turn_index"] == 1
        assert isinstance(during_calls[0]["user_item_id"], int)

        # Cancel the writer right inside await session.commit() so user_item_id never returns to ask_parent.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        after = await fluent_session.inspect_scope("tab-commit-cancel", profile_id="profile-a")
        after_calls = after["sessions"][0]["calls"]
        assert len(after_calls) == 1
        assert after_calls[0]["status"] == "canceled"
        assert after_calls[0]["source"] == "memory+db"
        assert after_calls[0]["turn_index"] == 1
        assert after_calls[0]["user_item_id"] == during_calls[0]["user_item_id"]

    async def test_post_restart_running_and_timed_out_fork_leaves_parent_turn_index_unset(self, multi_profile_dbs, monkeypatch):
        """S13: after restart, a running or timed-out fork off persisted history leaves parent_turn_index unset (never T0)."""
        db_a = multi_profile_dbs["profile-a"]
        base_time = datetime(2026, 5, 1, 13, 0, 0)
        async with db_a.async_session_maker() as s:
            chat = Chat(name="fluent", scope_kind="fluent", scope_key="tab-s13-restart")
            s.add(chat)
            await s.flush()
            u1 = ChatItem(chat_id=chat.id, item_type="user_message", message_text="turn 1", created_at=base_time)
            a1 = ChatItem(chat_id=chat.id, item_type="assistant_message", message_text="reply 1", created_at=base_time + timedelta(seconds=1))
            u2 = ChatItem(chat_id=chat.id, item_type="user_message", message_text="turn 2", created_at=base_time + timedelta(seconds=2))
            a2 = ChatItem(chat_id=chat.id, item_type="assistant_message", message_text="reply 2", created_at=base_time + timedelta(seconds=3))
            s.add_all([u1, a1, u2, a2])
            await s.commit()
            await s.refresh(chat)
            await s.refresh(u2)
            chat_id = chat.id
            u2_id = u2.id

        # Empty in-memory trace simulates process restart with persisted parent history still in DB.
        fluent_session.reset()

        fork_started = asyncio.Event()
        release_fork = asyncio.Event()

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return chat_id

        async def blocking_fork(profile_id, cid, text, **kwargs):
            fork_started.set()
            await release_fork.wait()
            return scoped.TurnResult(
                chat_id=cid, outcome="completed", text="ok",
                forked=True, fork_mode="native_fork",
                parent_turn_count=2, parent_anchor_item_id=u2_id,
            )

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_forked_turn", blocking_fork)

        running_task = asyncio.create_task(
            fluent_session.ask_forked("tab-s13-restart", [{"role": "user", "content": "in-flight fork"}], profile_id="profile-a", timeout=5.0)
        )
        await asyncio.wait_for(fork_started.wait(), timeout=2.0)

        # While running after restart, fork must NOT be mis-anchored to T0.
        live = await fluent_session.inspect_scope("tab-s13-restart", profile_id="profile-a")
        live_forks = [c for c in live["sessions"][0]["calls"] if c["kind"] == "fork"]
        assert len(live_forks) == 1
        assert live_forks[0]["status"] == "running"
        assert live_forks[0]["parent_turn_index"] is None

        # Once completed, the runtime's actual anchor resolves to T2.
        release_fork.set()
        assert await running_task == "ok"
        done = await fluent_session.inspect_scope("tab-s13-restart", profile_id="profile-a")
        done_forks = [c for c in done["sessions"][0]["calls"] if c["kind"] == "fork"]
        assert len(done_forks) == 1
        assert done_forks[0]["status"] == "completed"
        assert done_forks[0]["parent_turn_index"] == 2

        # A timed-out fork after restart must also keep parent_turn_index=None (never T0).
        async def slow_fork(profile_id, cid, text, **kwargs):
            await asyncio.sleep(5.0)
            return scoped.TurnResult(chat_id=cid, outcome="completed", text="late")

        monkeypatch.setattr(scoped, "run_forked_turn", slow_fork)
        with pytest.raises(asyncio.TimeoutError):
            await fluent_session.ask_forked("tab-s13-restart", [{"role": "user", "content": "timed out fork"}], profile_id="profile-a", timeout=0.05)

        after_to = await fluent_session.inspect_scope("tab-s13-restart", profile_id="profile-a")
        to_fork = [c for c in after_to["sessions"][0]["calls"] if c["request_text"] == "timed out fork"][0]
        assert to_fork["status"] == "timeout"
        assert to_fork["parent_turn_index"] is None

        # A completed fork whose runtime explicitly reports parent_turn_count=0 still displays T0.
        async def empty_prefix_fork(profile_id, cid, text, **kwargs):
            return scoped.TurnResult(
                chat_id=cid, outcome="completed", text="empty-prefix",
                forked=True, fork_mode="fresh_copy",
                parent_turn_count=0, parent_anchor_item_id=None,
            )

        monkeypatch.setattr(scoped, "run_forked_turn", empty_prefix_fork)
        assert await fluent_session.ask_forked("tab-s13-restart", [{"role": "user", "content": "empty prefix fork"}], profile_id="profile-a") == "empty-prefix"
        after_zero = await fluent_session.inspect_scope("tab-s13-restart", profile_id="profile-a")
        zero_fork = [c for c in after_zero["sessions"][0]["calls"] if c["request_text"] == "empty prefix fork"][0]
        assert zero_fork["parent_turn_index"] == 0



