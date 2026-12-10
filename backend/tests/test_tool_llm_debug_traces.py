"""Tests for unified ToolView Developer Mode LLM debug traces:
- ToolView Agent (``prompt_assistant.inspect_scope`` + ``GET /api/prompt/assistant/trace``)
- Prompt Improver (``prompt_improver_trace`` + ``GET /api/prompt/improver/trace``)
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import llm_resolver
import prompt_assistant
import prompt_improver_trace
from agent_runtime import scoped
from core.profile_context import ProfileScope
from core.dependencies import get_db_session
from database import Base, Chat, ChatItem, Database, RuntimeInput, RuntimeSession
from routes import prompt_assistant as prompt_assistant_routes
from routes import prompt_enhancement as prompt_enhancement_routes


def _assistant_app() -> FastAPI:
    app = FastAPI()
    app.include_router(prompt_assistant_routes.router)
    return app


def _enhancement_app() -> FastAPI:
    app = FastAPI()
    app.include_router(prompt_enhancement_routes.router)

    async def _dummy_session():
        yield None

    app.dependency_overrides[get_db_session] = _dummy_session
    return app


@pytest.fixture(autouse=True)
def _clean_trace_state(monkeypatch):
    import config as app_config

    monkeypatch.setattr(app_config.get_settings(), "developer_mode", True)
    prompt_assistant.reset_trace()
    prompt_improver_trace.reset()
    yield
    prompt_assistant.reset_trace()
    prompt_improver_trace.reset()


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


class TestPromptImproverTrace:
    def test_store_orders_newest_first_isolates_profiles_and_redacts_base64(self):
        e1, t1 = prompt_improver_trace.start_call(
            scope_key="tab-1",
            op="improve",
            label="Improve (fill)",
            mode="prose",
            level="fill",
            attempt=1,
            input_prompt="a cat on a roof",
            system_prompt="You are a prompt improver.",
            request_text="data:image/png;base64,ABCDEF1234567890",
            profile_id="profile-a",
            llm_config={"provider": "openai", "model": "gpt-5-mini"},
        )
        prompt_improver_trace.finish_call(
            e1,
            t1,
            status="completed",
            response_text="A ginger cat perched on a sunlit terracotta roof.",
            raw_response_text='"A ginger cat perched on a sunlit terracotta roof."',
        )

        e2, t2 = prompt_improver_trace.start_call(
            scope_key="tab-1",
            op="translate",
            label="Translate (ja)",
            target_language="ja",
            input_prompt="A ginger cat",
            system_prompt="Translate to Japanese.",
            request_text="Translate: A ginger cat",
            profile_id="profile-a",
            llm_config={"base_url": "claude://", "model": "claude-sonnet-4-6"},
        )
        prompt_improver_trace.finish_call(
            e2,
            t2,
            status="error",
            error="Upstream timeout",
            error_code="timeout",
        )

        e_other, t_other = prompt_improver_trace.start_call(
            scope_key="tab-1",
            op="improve",
            label="Other profile call",
            input_prompt="secret prompt",
            profile_id="profile-b",
        )
        prompt_improver_trace.finish_call(e_other, t_other, status="completed", response_text="secret out")

        snap_a = prompt_improver_trace.inspect_scope("tab-1", profile_id="profile-a")
        assert snap_a["scope_key"] == "tab-1"
        assert snap_a["profile_id"] == "profile-a"
        assert snap_a["total_count"] == 2
        assert snap_a["error_count"] == 1
        assert snap_a["running_count"] == 0
        # Newest first
        assert [c["op"] for c in snap_a["calls"]] == ["translate", "improve"]
        assert snap_a["calls"][0]["error"] == "Upstream timeout"
        assert snap_a["calls"][0]["error_code"] == "timeout"
        assert snap_a["calls"][0]["driver"] == "claude"
        assert "ABCDEF1234567890" not in (snap_a["calls"][1]["request_text"] or "")
        assert snap_a["calls"][1]["duration_ms"] is not None
        assert snap_a["calls"][1]["raw_response_text"] == '"A ginger cat perched on a sunlit terracotta roof."'

        snap_b = prompt_improver_trace.inspect_scope("tab-1", profile_id="profile-b")
        assert snap_b["total_count"] == 1
        assert snap_b["calls"][0]["response_text"] == "secret out"

    async def test_improve_translate_ideogram_routes_record_traces(self, monkeypatch):
        async def fake_llm_config(role, project_id=None):
            return {"provider": "openai", "model": "gpt-5-mini", "base_url": "https://api.openai.com/v1"}

        responses = iter([
            "A sunlit cobbled alley in warm afternoon light, 35mm film grain.",
            "暖かい午後の光に包まれた石畳の路地。",
            '{"high_level_description": "A sunlit cobbled alley", "style_description": {"medium": "photograph"}, '
            '"compositional_deconstruction": {"background": "A cobbled alley.", "elements": []}}',
        ])

        async def fake_llm_complete_text(*, config, messages, max_tokens=None, temperature=None, **kwargs):
            return next(responses)

        monkeypatch.setattr(llm_resolver, "get_effective_llm_config", fake_llm_config)
        monkeypatch.setattr(prompt_enhancement_routes, "llm_complete_text", fake_llm_complete_text)

        app = _enhancement_app()
        with ProfileScope("profile-a"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                r1 = await client.post("/api/prompt/improve", json={
                    "prompt": "sunlit alley",
                    "level": "fill",
                    "scope_key": "tab-improver-1",
                })
                assert r1.status_code == 200
                assert "cobbled alley" in r1.json()["improved_prompt"]

                r2 = await client.post("/api/prompt/translate", json={
                    "prompt": "sunlit alley",
                    "target_language": "Japanese",
                    "scope_key": "tab-improver-1",
                })
                assert r2.status_code == 200

                r3 = await client.post("/api/prompt/to-ideogram-json", json={
                    "prompt": "sunlit alley",
                    "scope_key": "tab-improver-1",
                })
                assert r3.status_code == 200

                trace_res = await client.get("/api/prompt/improver/trace", params={"scope_key": "tab-improver-1"})
                assert trace_res.status_code == 200
                data = trace_res.json()
                assert data["scope_key"] == "tab-improver-1"
                assert data["total_count"] == 3
                assert [c["op"] for c in data["calls"]] == ["ideogram_json", "translate", "improve"]
                assert all(c["status"] == "completed" for c in data["calls"])
                assert all(c["model"] == "gpt-5-mini" for c in data["calls"])
                assert data["calls"][0]["response_text"]
                assert data["calls"][2]["input_prompt"] == "sunlit alley"

                bad = await client.get("/api/prompt/improver/trace", params={"scope_key": "   "})
                assert bad.status_code == 400


class TestToolViewAgentTrace:
    async def test_inspect_scope_reconstructs_turns_tool_calls_context_and_isolates_profiles(self, multi_profile_dbs):
        db_a = multi_profile_dbs["profile-a"]
        db_b = multi_profile_dbs["profile-b"]
        base_time = datetime(2026, 4, 10, 14, 0, 0)

        async with db_a.async_session_maker() as s:
            # Older ended session
            old_chat = Chat(
                name="Old agent",
                scope_kind=prompt_assistant.KIND,
                scope_key="tab-agent-1",
                model_slug="claude-sonnet-4-6",
                created_at=base_time - timedelta(minutes=10),
                updated_at=base_time - timedelta(minutes=9),
                deleted_at=base_time - timedelta(minutes=8),
            )
            # Current live session
            live_chat = Chat(
                name="Live agent",
                scope_kind=prompt_assistant.KIND,
                scope_key="tab-agent-1",
                model_slug="gpt-5-mini",
                created_at=base_time,
                updated_at=base_time + timedelta(seconds=10),
            )
            # Unrelated Fluent chat on the same scope_key (must NOT appear in agent trace)
            fluent_chat = Chat(
                name="Fluent chat",
                scope_kind="fluent",
                scope_key="tab-agent-1",
                created_at=base_time,
            )
            s.add_all([old_chat, live_chat, fluent_chat])
            await s.flush()

            s.add(RuntimeSession(
                chat_id=live_chat.id,
                driver="openai",
                model="gpt-5-mini",
                vendor_session_id="resp_abc123",
                state="active",
                created_at=base_time,
                updated_at=base_time + timedelta(seconds=5),
            ))

            # Old session has 1 turn
            s.add_all([
                ChatItem(
                    chat_id=old_chat.id,
                    item_type="user_message",
                    message_text="Make it moody",
                    item_metadata=json.dumps({"user_text": "Make it moody"}),
                    created_at=base_time - timedelta(minutes=10),
                ),
                ChatItem(
                    chat_id=old_chat.id,
                    item_type="assistant_message",
                    message_text="Updated the lighting to moody twilight.",
                    created_at=base_time - timedelta(minutes=10) + timedelta(seconds=2),
                ),
            ])

            # Live session has 2 turns:
            # Turn 1: user message with hand-edit screen_edits + tool call + tool result + reply
            u1 = ChatItem(
                chat_id=live_chat.id,
                item_type="user_message",
                message_text="<system-reminder>\nUser edited prompt\n</system-reminder>\n\nAdd rain",
                item_metadata=json.dumps({"user_text": "Add rain"}),
                created_at=base_time + timedelta(seconds=1),
            )
            s.add(u1)
            await s.flush()
            u1_id = u1.id

            s.add(RuntimeInput(
                chat_id=live_chat.id,
                kind="user_message",
                input_uid="in-1",
                source_item_id=u1_id,
                payload=json.dumps({
                    "text": u1.message_text,
                    "context": {"prompt": "neon alley", "tool": "flux-dev"},
                }),
                state="done",
                created_at=base_time + timedelta(seconds=1),
            ))
            s.add_all([
                ChatItem(
                    chat_id=live_chat.id,
                    item_type="tool_call",
                    tool_call_id="tc-1",
                    tool_name="set_prompt",
                    tool_args=json.dumps({"prompt": "neon alley in heavy rain"}),
                    created_at=base_time + timedelta(seconds=2),
                ),
                ChatItem(
                    chat_id=live_chat.id,
                    item_type="tool_result",
                    tool_call_id="tc-1",
                    tool_result=json.dumps({"ok": True, "prompt": "neon alley in heavy rain"}),
                    created_at=base_time + timedelta(seconds=2, milliseconds=250),
                ),
                ChatItem(
                    chat_id=live_chat.id,
                    item_type="assistant_message",
                    message_text="Added heavy rain to the alley prompt.",
                    created_at=base_time + timedelta(seconds=3),
                ),
            ])

            # Turn 2: errored turn
            u2 = ChatItem(
                chat_id=live_chat.id,
                item_type="user_message",
                message_text="Switch to 16:9",
                item_metadata=json.dumps({"user_text": "Switch to 16:9"}),
                created_at=base_time + timedelta(seconds=5),
            )
            s.add(u2)
            await s.flush()
            u2_id = u2.id
            s.add(ChatItem(
                chat_id=live_chat.id,
                item_type="error",
                message_text="Model overloaded",
                created_at=base_time + timedelta(seconds=6),
            ))
            live_chat_id = live_chat.id
            old_chat_id = old_chat.id
            await s.commit()

        # Put a chat in profile-b on the same scope_key to verify isolation
        async with db_b.async_session_maker() as s:
            b_chat = Chat(
                name="Profile B agent",
                scope_kind=prompt_assistant.KIND,
                scope_key="tab-agent-1",
                created_at=base_time,
            )
            s.add(b_chat)
            await s.commit()

        # Record live outcome telemetry for Turn 1
        prompt_assistant.record_turn_outcome(
            scoped.TurnOutcome(
                kind=prompt_assistant.KIND,
                result=scoped.TurnResult(
                    chat_id=live_chat_id,
                    outcome="completed",
                    text="Added heavy rain to the alley prompt.",
                    driver="openai",
                    model="gpt-5-mini",
                    vendor_session_id="resp_abc123",
                    user_item_id=u1_id,
                ),
                llm_config=None,
                duration_ms=1840,
            ),
            profile_id="profile-a",
        )

        # Call via HTTP route as profile-a
        app = _assistant_app()
        with ProfileScope("profile-a"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                res = await client.get("/api/prompt/assistant/trace", params={"scope_key": "tab-agent-1"})
                assert res.status_code == 200
                data = res.json()

        assert data["scope_key"] == "tab-agent-1"
        assert data["profile_id"] == "profile-a"
        assert data["live_chat_id"] == live_chat_id
        assert data["live_session_id"] == f"chat:{live_chat_id}"
        assert data["system_prompt"]
        assert [sess["chat_id"] for sess in data["sessions"]] == [live_chat_id, old_chat_id]

        live = data["sessions"][0]
        assert live["status"] == "live"
        assert live["driver"] == "openai"
        assert live["model"] == "gpt-5-mini"
        assert live["turn_count"] == 2
        assert live["tool_call_count"] == 1
        assert live["error_count"] == 1
        assert len(live["runtime_sessions"]) == 1

        t1, t2 = live["turns"]
        assert t1["turn_index"] == 1
        assert t1["user_text"] == "Add rain"
        assert "<system-reminder>" in t1["model_text"]
        assert "neon alley" in (t1["context_text"] or "")
        assert t1["status"] == "completed"
        assert t1["duration_ms"] == 1840
        assert t1["source"] == "memory+db"
        assert len(t1["tool_calls"]) == 1
        assert t1["tool_calls"][0]["name"] == "set_prompt"
        assert t1["tool_calls"][0]["arguments"] == {"prompt": "neon alley in heavy rain"}
        assert t1["tool_calls"][0]["duration_ms"] == 250
        assert t1["tool_calls"][0]["is_error"] is False
        assert t1["response_text"] == "Added heavy rain to the alley prompt."

        assert t2["turn_index"] == 2
        assert t2["user_item_id"] == u2_id
        assert t2["status"] == "error"
        assert t2["error"] == "Model overloaded"

        # Strictly read-only on an unseen scope_key
        with ProfileScope("profile-a"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                empty_res = await client.get("/api/prompt/assistant/trace", params={"scope_key": "never-seen-tab"})
                assert empty_res.status_code == 200
                assert empty_res.json()["sessions"] == []

                bad = await client.get("/api/prompt/assistant/trace", params={"scope_key": "   "})
                assert bad.status_code == 400

        async with db_a.async_session_maker() as s:
            created = (await s.execute(
                select(Chat).where(Chat.scope_key == "never-seen-tab")
            )).scalars().all()
            assert created == []


class TestDeveloperModeTraceGuard:
    async def test_trace_routes_return_403_and_skip_capture_when_developer_mode_off(self, monkeypatch):
        import config as app_config

        monkeypatch.setattr(app_config.get_settings(), "developer_mode", False)

        # Prompt Improver capture must be skipped while Developer Mode is off.
        entry, started = prompt_improver_trace.start_call(
            scope_key="tab-dev-off",
            op="improve",
            label="Improve (fill)",
            input_prompt="secret draft prompt",
            profile_id="profile-a",
        )
        assert entry is None
        prompt_improver_trace.finish_call(entry, started, status="completed", response_text="secret reply")
        assert prompt_improver_trace.inspect_scope("tab-dev-off", profile_id="profile-a")["total_count"] == 0

        # ToolView Agent in-memory turn telemetry capture must also be skipped.
        prompt_assistant.record_turn_start(
            "profile-a",
            1,
            10,
            user_text="secret message",
            model_text="secret message",
            state_context={"prompt": "secret"},
        )
        assert prompt_assistant._turn_traces == {}

        # Both trace HTTP endpoints must refuse access with 403.
        enh_app = _enhancement_app()
        asst_app = _assistant_app()
        with ProfileScope("profile-a"):
            async with AsyncClient(transport=ASGITransport(app=enh_app), base_url="http://test") as client:
                r_imp = await client.get("/api/prompt/improver/trace", params={"scope_key": "tab-dev-off"})
                assert r_imp.status_code == 403
            async with AsyncClient(transport=ASGITransport(app=asst_app), base_url="http://test") as client:
                r_asst = await client.get("/api/prompt/assistant/trace", params={"scope_key": "tab-dev-off"})
                assert r_asst.status_code == 403

    async def test_mid_flight_developer_mode_disable_finalizes_batch_and_canceled_turns_without_payloads(
        self, monkeypatch, multi_profile_dbs
    ):
        import config as app_config

        # Start traces while Developer Mode is enabled.
        monkeypatch.setattr(app_config.get_settings(), "developer_mode", True)

        # 1. Prompt Improver call starts while dev mode is ON, finishes after dev mode is OFF.
        entry, started = prompt_improver_trace.start_call(
            scope_key="tab-mid-off",
            op="improve",
            label="Improve (fill)",
            input_prompt="initial prompt",
            profile_id="profile-a",
        )
        assert entry is not None

        # 2. ToolView Agent:
        #    - chat A: two-message batch (u1 + u2) completed while dev mode is OFF
        #    - chat B: single-message turn (u_cancel) canceled while dev mode is OFF (no reply/error ChatItem)
        db_a = multi_profile_dbs["profile-a"]
        base_time = datetime(2026, 4, 10, 15, 0, 0)
        async with db_a.async_session_maker() as s:
            chat_batch = Chat(
                name="Agent batch mid-off",
                scope_kind=prompt_assistant.KIND,
                scope_key="tab-mid-off",
                created_at=base_time,
                updated_at=base_time,
            )
            chat_cancel = Chat(
                name="Agent cancel mid-off",
                scope_kind=prompt_assistant.KIND,
                scope_key="tab-cancel-off",
                created_at=base_time,
                updated_at=base_time,
            )
            s.add_all([chat_batch, chat_cancel])
            await s.flush()
            u1 = ChatItem(
                chat_id=chat_batch.id,
                item_type="user_message",
                message_text="Brighten it",
                item_metadata=json.dumps({"user_text": "Brighten it"}),
                created_at=base_time,
            )
            u2 = ChatItem(
                chat_id=chat_batch.id,
                item_type="user_message",
                message_text="And make it warmer",
                item_metadata=json.dumps({"user_text": "And make it warmer"}),
                created_at=base_time + timedelta(seconds=1),
            )
            a_batch = ChatItem(
                chat_id=chat_batch.id,
                item_type="assistant_message",
                message_text="Brightened and warmed the lighting.",
                created_at=base_time + timedelta(seconds=2),
            )
            u_cancel = ChatItem(
                chat_id=chat_cancel.id,
                item_type="user_message",
                message_text="Cancel me",
                item_metadata=json.dumps({"user_text": "Cancel me"}),
                created_at=base_time,
            )
            s.add_all([u1, u2, a_batch, u_cancel])
            await s.flush()
            batch_chat_id, u1_id, u2_id = chat_batch.id, u1.id, u2.id
            cancel_chat_id, u_cancel_id = chat_cancel.id, u_cancel.id
            await s.commit()

        prompt_assistant.record_turn_start(
            "profile-a", batch_chat_id, u1_id,
            user_text="Brighten it", model_text="Brighten it", state_context={"prompt": "dim room"},
        )
        prompt_assistant.record_turn_start(
            "profile-a", batch_chat_id, u2_id,
            user_text="And make it warmer", model_text="And make it warmer", state_context={"prompt": "dim room"},
        )
        prompt_assistant.record_turn_start(
            "profile-a", cancel_chat_id, u_cancel_id,
            user_text="Cancel me", model_text="Cancel me", state_context={"prompt": "dim room"},
        )

        # Turn Developer Mode OFF mid-flight.
        monkeypatch.setattr(app_config.get_settings(), "developer_mode", False)

        # Sol S5: finish_call finalizes status/timing without capturing response/error payload.
        prompt_improver_trace.finish_call(
            entry,
            started,
            status="completed",
            response_text="secret improved response",
            raw_response_text="secret raw response",
        )
        assert entry["status"] == "completed"
        assert entry["ended_at"] is not None
        assert entry["response_text"] is None
        assert entry["raw_response_text"] is None

        # Sol S10a: two-message batch finishes while dev mode is OFF (only u1_id in user_item_id,
        # both in user_item_ids) -> BOTH u1 and u2 finalize to "completed" with timing only.
        prompt_assistant.record_turn_outcome(
            scoped.TurnOutcome(
                kind=prompt_assistant.KIND,
                result=scoped.TurnResult(
                    chat_id=batch_chat_id,
                    outcome="completed",
                    text="Brightened and warmed the lighting.",
                    driver="openai",
                    model="gpt-5-mini",
                    vendor_session_id="resp_secret",
                    user_item_id=u1_id,
                    user_item_ids=(u1_id, u2_id),
                ),
                llm_config=None,
                duration_ms=950,
            ),
            profile_id="profile-a",
        )
        for uid in (u1_id, u2_id):
            rec = prompt_assistant._turn_traces[("profile-a", batch_chat_id, uid)]
            assert rec["status"] == "completed"
            assert rec["duration_ms"] == 950
            assert rec["ended_at"] is not None
            assert rec["driver"] is None
            assert rec["model"] is None
            assert rec["vendor_session_id"] is None

        # Sol S10b: canceled single-message turn finishes while dev mode is OFF -> preserves "canceled".
        prompt_assistant.record_turn_outcome(
            scoped.TurnOutcome(
                kind=prompt_assistant.KIND,
                result=scoped.TurnResult(
                    chat_id=cancel_chat_id,
                    outcome="canceled",
                    error="User canceled",
                    driver="openai",
                    model="gpt-5-mini",
                    user_item_id=u_cancel_id,
                ),
                llm_config=None,
                duration_ms=320,
            ),
            profile_id="profile-a",
        )
        c_rec = prompt_assistant._turn_traces[("profile-a", cancel_chat_id, u_cancel_id)]
        assert c_rec["status"] == "canceled"
        assert c_rec["duration_ms"] == 320
        assert c_rec["error"] is None

        # Sol S10c: an unstarted turn finishing while dev mode is OFF creates NO new trace entry.
        prompt_assistant.record_turn_outcome(
            scoped.TurnOutcome(
                kind=prompt_assistant.KIND,
                result=scoped.TurnResult(
                    chat_id=9999,
                    outcome="completed",
                    user_item_id=8888,
                ),
                llm_config=None,
                duration_ms=100,
            ),
            profile_id="profile-a",
        )
        assert ("profile-a", 9999, 8888) not in prompt_assistant._turn_traces

        # Re-enabling Developer Mode shows accurate statuses for both the batch and the canceled turn.
        monkeypatch.setattr(app_config.get_settings(), "developer_mode", True)
        snap_batch = await prompt_assistant.inspect_scope("tab-mid-off", profile_id="profile-a")
        assert [t["status"] for t in snap_batch["sessions"][0]["turns"]] == ["completed", "completed"]

        snap_cancel = await prompt_assistant.inspect_scope("tab-cancel-off", profile_id="profile-a")
        assert [t["status"] for t in snap_cancel["sessions"][0]["turns"]] == ["canceled"]

    async def test_dropped_queued_inputs_finalize_as_canceled_without_inheriting_error(
        self, monkeypatch, multi_profile_dbs
    ):
        """Sol S11: When a turn fails and drops queued messages behind it, the failed turn gets
        error + provider metadata while dropped messages finalize as canceled with timing only."""
        import config as app_config

        monkeypatch.setattr(app_config.get_settings(), "developer_mode", True)
        db_a = multi_profile_dbs["profile-a"]
        base_time = datetime(2026, 4, 10, 16, 0, 0)
        async with db_a.async_session_maker() as s:
            chat = Chat(
                name="Agent drop test",
                scope_kind=prompt_assistant.KIND,
                scope_key="tab-drop-1",
                created_at=base_time,
                updated_at=base_time,
            )
            s.add(chat)
            await s.flush()
            u_failed = ChatItem(
                chat_id=chat.id,
                item_type="user_message",
                message_text="First message",
                item_metadata=json.dumps({"user_text": "First message"}),
                created_at=base_time,
            )
            u_queued = ChatItem(
                chat_id=chat.id,
                item_type="user_message",
                message_text="Queued second message",
                item_metadata=json.dumps({"user_text": "Queued second message"}),
                created_at=base_time + timedelta(seconds=1),
            )
            s.add_all([u_failed, u_queued])
            await s.flush()
            cid, u_failed_id, u_queued_id = chat.id, u_failed.id, u_queued.id
            # Persisted error row written AFTER the queued message, pointing to u_failed via source_item_id.
            s.add(ChatItem(
                chat_id=chat.id,
                item_type="error",
                message_text="Upstream 500",
                item_metadata=json.dumps({"code": "upstream_error", "source_item_id": u_failed_id}),
                created_at=base_time + timedelta(seconds=2),
            ))
            await s.commit()

        prompt_assistant.record_turn_start(
            "profile-a", cid, u_failed_id, user_text="First message", model_text="First message",
        )
        prompt_assistant.record_turn_start(
            "profile-a", cid, u_queued_id, user_text="Queued second message", model_text="Queued second message",
        )

        prompt_assistant.record_turn_outcome(
            scoped.TurnOutcome(
                kind=prompt_assistant.KIND,
                result=scoped.TurnResult(
                    chat_id=cid,
                    outcome="error",
                    error="Upstream 500",
                    error_code="upstream_error",
                    driver="openai",
                    model="gpt-5-mini",
                    user_item_id=u_failed_id,
                    user_item_ids=(u_failed_id,),
                    dropped_user_item_ids=(u_queued_id,),
                ),
                llm_config=None,
                duration_ms=420,
            ),
            profile_id="profile-a",
        )

        snap = await prompt_assistant.inspect_scope("tab-drop-1", profile_id="profile-a")
        t_failed, t_queued = snap["sessions"][0]["turns"]
        assert t_failed["status"] == "error"
        assert t_failed["error"] == "Upstream 500"
        assert t_failed["driver"] == "openai"
        assert t_failed["model"] == "gpt-5-mini"

        assert t_queued["status"] == "canceled"
        assert t_queued["error"] is None
        assert t_queued["error_code"] is None
        assert t_queued["driver"] is None
        assert t_queued["model"] is None
        assert t_queued["ended_at"] is not None



