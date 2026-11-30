"""Focused unit tests verifying cross-profile isolation across backend scoping fixes."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core.profile_context import ProfileScope, get_current_profile


# ---------------------------------------------------------------------------
# 1. Folder fallback isolation (/api/config, /api/filter-counts, /api/trash/filter-counts)
# ---------------------------------------------------------------------------


async def test_config_and_filter_counts_never_fall_back_to_global_media_paths(
    db_session,
):
    from routes.processing import get_config, get_filter_counts
    from routes.trash import get_trash_filter_counts

    secret_b = "/media/profile_b_secret"
    profile_configs = {
        "profile_a": SimpleNamespace(id="profile_a", folders=[]),
        "profile_b": SimpleNamespace(
            id="profile_b", folders=[SimpleNamespace(path=secret_b)]
        ),
    }

    fake_settings = SimpleNamespace(
        media_paths=[secret_b],
        get_folders_for_profile=lambda pid: profile_configs[pid].folders,
    )
    fake_registry = SimpleNamespace(
        get_profile_config=lambda pid: profile_configs.get(pid),
    )

    with (
        patch("routes.processing.get_settings", return_value=fake_settings),
        patch("routes.processing.get_database_registry", return_value=fake_registry),
        patch("config.get_settings", return_value=fake_settings),
        patch("database_registry.get_database_registry", return_value=fake_registry),
    ):
        async with db_session() as session:
            with ProfileScope("profile_a"):
                cfg_a = await get_config()
                counts_a = await get_filter_counts(
                    prompt_query=None,
                    media_types=None,
                    excluded_media_types=None,
                    resolutions=None,
                    excluded_resolutions=None,
                    folders=None,
                    excluded_folders=None,
                    is_generated=None,
                    marker_ids=None,
                    excluded_marker_ids=None,
                    tag_ids=None,
                    excluded_tag_ids=None,
                    similar_to=None,
                    similar_face_to=None,
                    similarity_threshold=None,
                    tag_limit=50,
                    project_ids=None,
                    excluded_project_ids=None,
                    has_project=None,
                    tool_ids=None,
                    excluded_tool_ids=None,
                    tool_limit=50,
                    session=session,
                )
                trash_counts_a = await get_trash_filter_counts(
                    prompt_query=None,
                    media_types=None,
                    excluded_media_types=None,
                    resolutions=None,
                    excluded_resolutions=None,
                    folders=None,
                    excluded_folders=None,
                    is_generated=None,
                    marker_ids=None,
                    excluded_marker_ids=None,
                    tag_ids=None,
                    excluded_tag_ids=None,
                    tag_limit=50,
                    session=session,
                )

            with ProfileScope("profile_b"):
                cfg_b = await get_config()
                counts_b = await get_filter_counts(
                    prompt_query=None,
                    media_types=None,
                    excluded_media_types=None,
                    resolutions=None,
                    excluded_resolutions=None,
                    folders=None,
                    excluded_folders=None,
                    is_generated=None,
                    marker_ids=None,
                    excluded_marker_ids=None,
                    tag_ids=None,
                    excluded_tag_ids=None,
                    similar_to=None,
                    similar_face_to=None,
                    similarity_threshold=None,
                    tag_limit=50,
                    project_ids=None,
                    excluded_project_ids=None,
                    has_project=None,
                    tool_ids=None,
                    excluded_tool_ids=None,
                    tool_limit=50,
                    session=session,
                )
                trash_counts_b = await get_trash_filter_counts(
                    prompt_query=None,
                    media_types=None,
                    excluded_media_types=None,
                    resolutions=None,
                    excluded_resolutions=None,
                    folders=None,
                    excluded_folders=None,
                    is_generated=None,
                    marker_ids=None,
                    excluded_marker_ids=None,
                    tag_ids=None,
                    excluded_tag_ids=None,
                    tag_limit=50,
                    session=session,
                )

    assert cfg_a["media_paths"] == []
    assert counts_a["folders"] == {}
    assert trash_counts_a["folders"] == {}

    assert cfg_b["media_paths"] == [secret_b]
    assert list(counts_b["folders"].keys()) == [secret_b]
    assert list(trash_counts_b["folders"].keys()) == [secret_b]


# ---------------------------------------------------------------------------
# 2. Delete worker ProfileScope & profile-scoped WS broadcasts
# ---------------------------------------------------------------------------


async def test_delete_worker_enters_profile_scope_and_scopes_broadcasts(db_session):
    from database import Asset, DeleteOperation, DeleteOperationItem
    import delete_operations as del_ops

    observed_broadcasts = []

    async def capture_broadcast(event, data, include_profile=True):
        observed_broadcasts.append(
            (event, dict(data), include_profile, get_current_profile())
        )

    fake_ws = SimpleNamespace(broadcast=capture_broadcast)

    # Seed real rows for profile_b:
    # 1) A queued asset op at references_scrubbed pointing at a real Asset (exercises
    #    asset_identities_deleted / assets_permanently_deleted / singular variants)
    # 2) A staged asset op with a media_deleted item (exercises media_permanently_deleted)
    # 3) A running empty_trash op ready to complete (exercises delete_operation_completed & trash_emptied)
    async with db_session() as session:
        asset = Asset(asset_type="image", state="deleting")
        session.add(asset)
        await session.flush()

        op_stage = DeleteOperation(
            profile_id="profile_b",
            kind="asset",
            status="queued",
            current_phase="identity_refs_scrubbed",
            total_items=1,
            processed_items=0,
            deleted_items=0,
            failed_items=0,
            asset_id=asset.id,
        )
        op_finalize = DeleteOperation(
            profile_id="profile_b",
            kind="asset",
            status="running",
            total_items=1,
            processed_items=0,
            deleted_items=0,
            failed_items=0,
            asset_id=asset.id + 1000,
        )
        op_empty = DeleteOperation(
            profile_id="profile_b",
            kind="empty_trash",
            status="running",
            total_items=1,
            processed_items=1,
            deleted_items=1,
            failed_items=0,
        )
        session.add_all([op_stage, op_finalize, op_empty])
        await session.flush()

        session.add(
            DeleteOperationItem(
                operation_id=op_finalize.id,
                media_id=42,
                state="media_deleted",
            )
        )
        await session.commit()
        op_stage_id = op_stage.id
        op_finalize_id = op_finalize.id

    fake_db = SimpleNamespace(async_session_maker=db_session)
    fake_registry = SimpleNamespace(
        has_profile=lambda pid: pid == "profile_b",
        get_database=lambda pid: fake_db,
    )

    # Run everything while ambient ProfileScope is profile_a; every delete worker
    # broadcast for profile_b must switch to ProfileScope("profile_b"), include
    # profile_id="profile_b", and set include_profile=True.
    with (
        ProfileScope("profile_a"),
        patch.object(del_ops, "ws_manager", fake_ws),
        patch.object(del_ops, "get_database_registry", return_value=fake_registry),
        patch.object(del_ops, "_truncate_privacy_wal", AsyncMock(return_value=True)),
    ):
        await del_ops._stage_queued_asset_identities(
            fake_db, "profile_b", [op_stage_id]
        )
        await del_ops._finalize_staged_asset_batch(
            fake_db, profile_id="profile_b", operation_ids=[op_finalize_id]
        )
        # Process profile_b via _process_profile to finish empty_trash (trash_emptied)
        for _ in range(5):
            worked = await del_ops._process_profile("profile_b")
            if not worked:
                break

    events = {ev for ev, _, _, _ in observed_broadcasts}
    assert "asset_identities_deleted" in events
    assert "assets_permanently_deleted" in events
    assert "asset_identity_deleted" in events
    assert "asset_permanently_deleted" in events
    assert "media_permanently_deleted" in events
    assert "trash_emptied" in events

    for ev, data, include_profile, scope_pid in observed_broadcasts:
        assert include_profile is True, f"{ev} must set include_profile=True"
        assert data.get("profile_id") == "profile_b", f"{ev} missing profile_id"
        assert scope_pid == "profile_b", f"{ev} broadcast outside ProfileScope(profile_b)"


# ---------------------------------------------------------------------------
# 3. Profile-scoped SSE /api/progress
# ---------------------------------------------------------------------------


async def test_sse_progress_isolates_active_profile():
    from ingestion import MediaIngestion
    from routes.realtime import get_progress_stream

    ing = MediaIngestion.__new__(MediaIngestion)
    ing.progress_by_profile = {}
    ing._worker_profiles = {}
    ing.active_workers = {"clip": set(), "face_detection": set(), "video_frames": set()}

    prog_a = ing.get_progress("profile_a")
    prog_a.current_operation = "Scanning folders"
    prog_a.current_file = "/secret/profile_a_photo.png"
    prog_a.phase_stats["metadata"] = {
        "pending": 6,
        "processing": 0,
        "completed": 4,
        "failed": 0,
    }

    prog_b = ing.get_progress("profile_b")
    prog_b.current_operation = "Idle"
    prog_b.current_file = ""

    with (
        patch("routes.realtime.get_ingestion", return_value=ing),
        ProfileScope("profile_b"),
    ):
        response = await get_progress_stream()
        # Pull one chunk from the SSE generator (even after leaving ProfileScope)
        gen = response.body_iterator
        chunk = await gen.__anext__()
        await gen.aclose()

    payload = json.loads(chunk["data"])
    assert payload["profile_id"] == "profile_b"
    assert payload["current_file"] == ""
    assert payload["current_operation"] == "Idle"
    assert payload["total_files"] == 0
    assert "profile_a_photo.png" not in chunk["data"]

    dict_a = ing.get_progress_dict("profile_a")
    assert dict_a["profile_id"] == "profile_a"
    assert dict_a["current_file"] == "/secret/profile_a_photo.png"
    assert dict_a["total_files"] == 10
    assert dict_a["processed_files"] == 4


# ---------------------------------------------------------------------------
# 4. Profile-scoped background media & processing monitors
# ---------------------------------------------------------------------------


async def test_monitor_media_changes_and_processing_stats_are_profile_scoped():
    from utils.background_tasks import monitor_media_changes, monitor_processing_stats

    # Part A: monitor_media_changes
    counts_seq = {
        "alpha": [5, 5],
        "beta": [0, 3],
    }
    call_idx = {"alpha": 0, "beta": 0}

    def make_db(pid: str):
        @asynccontextmanager
        async def sm():
            idx = min(call_idx[pid], len(counts_seq[pid]) - 1)
            val = counts_seq[pid][idx]
            call_idx[pid] += 1
            yield SimpleNamespace(
                execute=AsyncMock(return_value=SimpleNamespace(scalar=lambda: val))
            )

        return SimpleNamespace(async_session_maker=sm)

    dbs = {"alpha": make_db("alpha"), "beta": make_db("beta")}
    settings = SimpleNamespace(
        profiles=[SimpleNamespace(id="alpha"), SimpleNamespace(id="beta")],
        clip=SimpleNamespace(enabled=False),
        face_detection=SimpleNamespace(enabled=True),
    )
    registry = MagicMock()
    registry.has_profile.return_value = True
    registry.get_database.side_effect = lambda pid: dbs[pid]

    media_events = []

    async def capture_media_ws(event, data, include_profile=True):
        media_events.append((event, dict(data), include_profile, get_current_profile()))

    ticks = 0

    async def sleep_media(_sec):
        nonlocal ticks
        ticks += 1
        if ticks >= 3:
            raise asyncio.CancelledError

    ws_media = SimpleNamespace(broadcast=capture_media_ws)
    with (
        patch("utils.background_tasks.get_settings", return_value=settings),
        patch("utils.background_tasks.get_database_registry", return_value=registry),
        patch("utils.background_tasks.asyncio.sleep", side_effect=sleep_media),
    ):
        await monitor_media_changes(ws_media)

    assert len(media_events) == 1
    ev, data, include_profile, scope_pid = media_events[0]
    assert ev == "media_added"
    assert include_profile is True
    assert data["profile_id"] == "beta"
    assert data["count"] == 3
    assert data["total"] == 3
    assert scope_pid == "beta"

    # Part B: monitor_processing_stats assets_updated per-profile
    meta_completed = {"alpha": [0, 0], "beta": [0, 2]}
    stats_idx = {"alpha": 0, "beta": 0}

    def make_stats_db(pid: str):
        @asynccontextmanager
        async def sm():
            idx = min(stats_idx[pid], len(meta_completed[pid]) - 1)
            completed_val = meta_completed[pid][idx]
            stats_idx[pid] += 1
            row = SimpleNamespace(
                metadata_pending=0 if pid == "alpha" else (2 - completed_val),
                metadata_processing=0,
                metadata_completed=completed_val,
                metadata_failed=0,
                clip_pending=0,
                clip_processing=0,
                clip_completed=0,
                clip_failed=0,
                face_detection_pending=0,
                face_detection_processing=0,
                face_detection_completed=0,
                face_detection_failed=0,
            )
            yield SimpleNamespace(
                execute=AsyncMock(return_value=SimpleNamespace(one=lambda: row))
            )

        return SimpleNamespace(async_session_maker=sm)

    stats_dbs = {"alpha": make_stats_db("alpha"), "beta": make_stats_db("beta")}
    registry.get_database.side_effect = lambda pid: stats_dbs[pid]

    proc_events = []

    async def capture_proc_ws(event, data, include_profile=True):
        proc_events.append((event, dict(data), include_profile, get_current_profile()))

    ticks2 = 0

    async def sleep_proc(_sec):
        nonlocal ticks2
        ticks2 += 1
        if ticks2 >= 3:
            raise asyncio.CancelledError

    ws_proc = SimpleNamespace(broadcast=capture_proc_ws)
    with (
        patch("utils.background_tasks.get_settings", return_value=settings),
        patch("utils.background_tasks.get_database_registry", return_value=registry),
        patch("utils.background_tasks.asyncio.sleep", side_effect=sleep_proc),
        patch(
            "routes.processing.compute_processing_stats",
            AsyncMock(return_value={"face_detection": {"pending": 0}}),
        ),
    ):
        await monitor_processing_stats(ws_proc)

    assets_updates = [item for item in proc_events if item[0] == "assets_updated"]
    assert len(assets_updates) == 1
    _, a_data, a_inc, a_scope = assets_updates[0]
    assert a_inc is True
    assert a_data["profile_id"] == "beta"
    assert a_scope == "beta"

    for ev, payload, inc, scope_pid in proc_events:
        assert inc is True, f"{ev} must be profile-scoped"
        assert payload["profile_id"] == scope_pid


# ---------------------------------------------------------------------------
# 5. Profile-scoped pending crash reports
# ---------------------------------------------------------------------------


async def test_crash_reports_isolated_per_profile(tmp_path: Path, monkeypatch):
    import crash_reports
    from routes.feedback import (
        CrashDecisionRequest,
        UpdateConsentRequest,
        crash_decision,
        pending_crashes,
        update_consent,
    )

    monkeypatch.setattr(crash_reports, "get_pending_dir", lambda: tmp_path / "pending")
    monkeypatch.setattr("distribution.is_official", lambda: True)
    monkeypatch.setattr("routes.feedback.is_official", lambda: True)
    monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: False)
    monkeypatch.setattr(
        "routes.feedback.is_privacy_lockdown_enabled", lambda: False
    )

    fake_settings = SimpleNamespace(
        feedback=SimpleNamespace(
            crash_reports="ask",
            thumbs_consent="ask",
            model_dump=lambda: {
                "crash_reports": "ask",
                "thumbs_consent": "ask",
            },
        )
    )
    monkeypatch.setattr("config.get_settings", lambda: fake_settings)
    monkeypatch.setattr("config_writer.patch_global_section", lambda *_a, **_kw: None)

    ws_events = []

    async def capture_ws(event, data, include_profile=True):
        ws_events.append((event, dict(data), include_profile))

    monkeypatch.setattr(
        "utils.websocket.ws_manager", SimpleNamespace(broadcast=capture_ws)
    )

    with ProfileScope("profile_a"):
        path_a = crash_reports.record_crash(RuntimeError("crash in profile A"))
    with ProfileScope("profile_b"):
        path_b = crash_reports.record_crash(ValueError("secret crash in profile B"))

    assert path_a is not None and path_b is not None
    assert json.loads(path_a.read_text())["profile_id"] == "profile_a"
    assert json.loads(path_b.read_text())["profile_id"] == "profile_b"

    # Let scheduled _broadcast_pending tasks complete
    await asyncio.sleep(0)
    pending_ws = [e for e in ws_events if e[0] == "crash_reports_pending"]
    assert len(pending_ws) == 2
    assert ("crash_reports_pending", {"count": 1, "profile_id": "profile_a"}, True) in pending_ws
    assert ("crash_reports_pending", {"count": 1, "profile_id": "profile_b"}, True) in pending_ws

    # GET /api/feedback/crashes/pending isolates by active profile
    with ProfileScope("profile_a"):
        resp_a = await pending_crashes()
    with ProfileScope("profile_b"):
        resp_b = await pending_crashes()

    assert [r["message"] for r in resp_a["reports"]] == ["crash in profile A"]
    assert [r["message"] for r in resp_b["reports"]] == ["secret crash in profile B"]

    # Dismissing in profile_a leaves profile_b untouched
    with ProfileScope("profile_a"):
        res = await crash_decision(CrashDecisionRequest(action="dismiss"))
    assert res == {"status": "success", "discarded": 1}
    assert len(crash_reports.list_pending(profile_id="profile_a")) == 0
    assert len(crash_reports.list_pending(profile_id="profile_b")) == 1

    # Sending in profile_b strips internal profile_id from uploaded crash body
    uploaded = []

    async def fake_submit(**kwargs):
        uploaded.append(kwargs)
        return "fb-1"

    monkeypatch.setattr("feedback_client.submit_feedback", fake_submit)
    with ProfileScope("profile_b"):
        send_res = await crash_reports.send_pending(track=False)
    assert send_res.sent == 1 and not send_res.failed
    assert len(uploaded) == 1
    crash_body = json.loads(uploaded[0]["crash"].decode("utf-8"))
    assert "profile_id" not in crash_body
    assert crash_body["message"] == "secret crash in profile B"

    # Setting global consent to 'never' clears pending crashes across all profiles
    with ProfileScope("profile_a"):
        crash_reports.record_crash(RuntimeError("a2"))
    with ProfileScope("profile_b"):
        crash_reports.record_crash(ValueError("b2"))
    with ProfileScope("profile_a"):
        await update_consent(UpdateConsentRequest(subject="crash", value="never"))
    assert crash_reports.list_pending(include_all=True) == []


# ---------------------------------------------------------------------------
# 6. Generation batch settlement & WS ACTIVITY_TRIGGER_EVENTS
# ---------------------------------------------------------------------------


async def test_batch_completion_broadcasts_scoped_to_job_profile(db_session):
    from database import GenerationJob
    from generation_queue import GenerationQueue

    fake_db = SimpleNamespace(async_session_maker=db_session)

    async with db_session() as session:
        job = GenerationJob(
            generator_type="test",
            generator_name="test",
            tool_id="test_tool",
            model_name="test_model",
            status="cancelled",
            folder_path="/tmp",
            parameters=json.dumps({"_batch_presentation_only": True}),
            batch_id="batch-b-1",
            batch_total=1,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)

    broadcasts = []

    async def capture_ws(event, data, include_profile=True):
        broadcasts.append((event, dict(data), include_profile, get_current_profile()))

    mgr = GenerationQueue()
    mgr._websocket_manager = SimpleNamespace(broadcast=capture_ws)
    mgr._get_db = lambda pid: fake_db

    # Even when ambient profile is profile_a, batch completion for profile_b
    # must enter ProfileScope("profile_b") and pass explicit profile_id="profile_b".
    with ProfileScope("profile_a"):
        await mgr._handle_batch_job_completion(job, None, "profile_b")

    events = [ev for ev, _, _, _ in broadcasts]
    assert events == ["batch_job_completed", "generation_jobs_scrubbed", "batch_completed"]
    for ev, data, include_profile, scope_pid in broadcasts:
        assert include_profile is True
        assert data["profile_id"] == "profile_b", f"{ev} missing explicit profile_id"
        assert scope_pid == "profile_b", f"{ev} ran under wrong profile scope"


async def test_ws_activity_trigger_passes_explicit_profile_id():
    from utils.websocket import WebSocketManager

    mgr = WebSocketManager()
    dummy_ws = MagicMock()
    dummy_client = MagicMock()
    dummy_client.frame_for = MagicMock(return_value=None)
    mgr._clients[dummy_ws] = dummy_client

    scheduled = []

    def fake_schedule(profile_id=None):
        scheduled.append(profile_id)

    with (
        patch(
            "project_activity.schedule_project_activity_broadcast",
            side_effect=fake_schedule,
        ),
        patch.object(mgr, "required_pin_hash", return_value=None),
    ):
        # Case 1: explicit profile_id in payload while ambient profile is different
        with ProfileScope("profile_a"):
            await mgr.broadcast(
                "generation_job_completed",
                {"profile_id": "profile_b", "job": {"id": 1}},
            )

        # Case 2: profile_id resolved from active ProfileScope before trigger hook
        with ProfileScope("profile_b"):
            await mgr.broadcast(
                "generation_job_started",
                {"job": {"id": 2}},
            )

    assert scheduled == ["profile_b", "profile_b"]


# ---------------------------------------------------------------------------
# 7. Prompt-programs _judges and _pools isolation
# ---------------------------------------------------------------------------


async def test_llm_judge_cache_is_keyed_by_profile_and_project(monkeypatch):
    from prompt_programs import llm_judge

    llm_judge.reset()

    async def fake_effective_cfg(role, project_id):
        pid = get_current_profile()
        return SimpleNamespace(
            model=f"model-{pid}-p{project_id}",
            url=f"http://{pid}.local",
            provider_kind="local",
        )

    monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_effective_cfg)

    with ProfileScope("profile_a"):
        j_a1 = await llm_judge.ready(project_id=1)
        j_a_none = await llm_judge.ready(project_id=None)

    with ProfileScope("profile_b"):
        j_b1 = await llm_judge.ready(project_id=1)
        j_b_none = await llm_judge.ready(project_id=None)

    assert j_a1 is not None and j_b1 is not None and j_a1 is not j_b1
    assert j_a_none is not None and j_b_none is not None and j_a_none is not j_b_none
    assert j_a1.cfg.model == "model-profile_a-p1"
    assert j_b1.cfg.model == "model-profile_b-p1"

    with ProfileScope("profile_a"):
        assert llm_judge.current(project_id=1) is j_a1
        assert llm_judge.current(project_id=None) is j_a_none
    with ProfileScope("profile_b"):
        assert llm_judge.current(project_id=1) is j_b1
        assert llm_judge.current(project_id=None) is j_b_none

    llm_judge.reset()


async def test_prompt_program_events_pools_isolated_by_profile(tmp_path: Path, monkeypatch):
    from prompt_programs import events
    from prompt_programs.variant_pools import VariantStore

    sent = []

    async def capture_ws(event, data, include_profile=True):
        sent.append((event, dict(data), include_profile))

    monkeypatch.setattr("utils.websocket.ws_manager", SimpleNamespace(broadcast=capture_ws))
    monkeypatch.setattr(events, "_pools", events.OrderedDict())
    monkeypatch.setattr(events, "_pending", {})
    monkeypatch.setattr(events, "_flush", None)
    monkeypatch.setattr(events, "_last", float("-inf"))
    monkeypatch.setattr(events, "GATHER", 0.01)

    shared_pool = "a" * 32
    events.watch({"key": "prompt_key_a", "slots": [{"pool": shared_pool}]}, "profile_a")
    events.watch({"key": "prompt_key_b", "slots": [{"pool": shared_pool}]}, "profile_b")

    # Mutating profile_b's VariantStore notifies ONLY profile_b's prompt key
    store_b = VariantStore(tmp_path / "b", profile_id="profile_b")
    store_b.append(shared_pool, {"batch": 1, "variants": [{"text": "warm glow"}]})

    await asyncio.sleep(0.05)

    assert sent == [
        (
            events.EVENT,
            {"key": "prompt_key_b", "profile_id": "profile_b"},
            True,
        )
    ]


# ---------------------------------------------------------------------------
# 8. Real WebSocketManager delivery for processing_stats (legacy / profile-less / PIN)
# ---------------------------------------------------------------------------


async def test_processing_stats_delivered_only_to_matching_scoped_sockets():
    import bcrypt
    from utils.background_tasks import _broadcast_profile_processing_stats
    from utils.websocket import RealtimeScope, WebSocketManager

    pin_hash = bcrypt.hashpw(b"1234", bcrypt.gensalt(rounds=4)).decode()
    pins = {"locked": pin_hash}

    class FakeSocket:
        def __init__(self):
            self.messages = []

        async def send_text(self, message):
            self.messages.append(json.loads(message))

        async def close(self, code=1000):
            pass

        def of(self, event):
            return [m["data"] for m in self.messages if m["event"] == event]

    def scoped(pid: str) -> RealtimeScope:
        s = RealtimeScope()
        s.profile_id = pid
        return s

    manager = WebSocketManager(
        pin_hash_for=lambda pid: pins.get(pid),
        pin_unlocked=lambda pid, h: pins.get(pid) == h,
    )
    legacy = FakeSocket()
    profileless = FakeSocket()
    alpha = FakeSocket()
    beta = FakeSocket()
    locked_intruder = FakeSocket()
    locked_owner = FakeSocket()

    manager.attach(legacy)
    manager.attach(profileless, RealtimeScope())
    manager.attach(alpha, scoped("alpha"))
    manager.attach(beta, scoped("beta"))
    manager.attach(locked_intruder, scoped("locked"))
    manager.attach(
        locked_owner,
        scoped("locked"),
        await manager.prove_pin("locked", "1234"),
    )

    @asynccontextmanager
    async def dummy_session():
        yield MagicMock()

    registry = MagicMock()
    registry.get_database.return_value = SimpleNamespace(async_session_maker=dummy_session)

    async def fake_compute(_session):
        return {"clip": {"pending": 7, "owner": get_current_profile()}}

    with patch("routes.processing.compute_processing_stats", side_effect=fake_compute):
        await _broadcast_profile_processing_stats(
            manager, registry, "beta", {"clip": {"pending": 7}}
        )
        await _broadcast_profile_processing_stats(
            manager, registry, "locked", {"clip": {"pending": 3}}
        )
    await manager.drain()

    # Legacy, profile-less, wrong-profile, and unproven-PIN sockets receive nothing.
    assert legacy.of("processing_stats") == []
    assert profileless.of("processing_stats") == []
    assert alpha.of("processing_stats") == []
    assert locked_intruder.of("processing_stats") == []

    # Matching scoped sockets receive strictly their own profile's snapshot.
    beta_msgs = beta.of("processing_stats")
    assert len(beta_msgs) == 1
    assert beta_msgs[0]["profile_id"] == "beta"
    assert beta_msgs[0]["profile_phase_stats"]["clip"]["owner"] == "beta"

    locked_msgs = locked_owner.of("processing_stats")
    assert len(locked_msgs) == 1
    assert locked_msgs[0]["profile_id"] == "locked"
    assert locked_msgs[0]["profile_phase_stats"]["clip"]["owner"] == "locked"

    # Tagged crash_reports_pending obeys the same matching-scope + PIN guard;
    # untagged crash_reports_pending stays global.
    await manager.broadcast(
        "crash_reports_pending",
        {"count": 1, "profile_id": "beta"},
        include_profile=True,
    )
    await manager.broadcast(
        "crash_reports_pending",
        {"count": 2, "profile_id": "locked"},
        include_profile=True,
    )
    await manager.broadcast(
        "crash_reports_pending",
        {"count": 3},
        include_profile=False,
    )
    await manager.drain()

    assert legacy.of("crash_reports_pending") == [{"count": 3}]
    assert profileless.of("crash_reports_pending") == [{"count": 3}]
    assert alpha.of("crash_reports_pending") == [{"count": 3}]
    assert locked_intruder.of("crash_reports_pending") == [{"count": 3}]
    assert beta.of("crash_reports_pending") == [
        {"count": 1, "profile_id": "beta"},
        {"count": 3},
    ]
    assert locked_owner.of("crash_reports_pending") == [
        {"count": 2, "profile_id": "locked"},
        {"count": 3},
    ]


# ---------------------------------------------------------------------------
# 9. ASGI unhandled exception crash attribution & malformed pending file guard
# ---------------------------------------------------------------------------


async def test_asgi_unhandled_exception_tags_crash_with_request_profile(
    tmp_path: Path, monkeypatch
):
    import httpx
    import crash_reports
    from core.app import create_app
    from routes.feedback import router as feedback_router

    pending_dir = tmp_path / "pending"
    monkeypatch.setattr(crash_reports, "get_pending_dir", lambda: pending_dir)
    monkeypatch.setattr("distribution.is_official", lambda: True)
    monkeypatch.setattr("routes.feedback.is_official", lambda: True)
    monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: False)
    monkeypatch.setattr("routes.feedback.is_privacy_lockdown_enabled", lambda: False)

    fake_settings = SimpleNamespace(
        profiles=[
            SimpleNamespace(id="profile_a", pin_hash=None),
            SimpleNamespace(id="profile_b", pin_hash=None),
        ],
        get_profile=lambda pid: SimpleNamespace(id=pid, pin_hash=None),
        feedback=SimpleNamespace(crash_reports="ask", thumbs_consent="ask"),
    )
    fake_registry = SimpleNamespace(
        has_profile=lambda pid: pid in {"profile_a", "profile_b"},
        list_profiles=lambda: [{"id": "profile_a"}, {"id": "profile_b"}],
    )
    monkeypatch.setattr("core.middleware.get_database_registry", lambda: fake_registry)
    monkeypatch.setattr("core.middleware.get_settings", lambda: fake_settings)
    monkeypatch.setattr("config.get_settings", lambda: fake_settings)
    monkeypatch.setattr(
        "utils.websocket.ws_manager", SimpleNamespace(broadcast=AsyncMock())
    )

    app = create_app()
    app.include_router(feedback_router)

    @app.get("/api/_test_crash_boom")
    async def _boom():
        raise RuntimeError("unhandled profile B crash")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        crash_resp = await client.get(
            "/api/_test_crash_boom", headers={"X-Profile-ID": "profile_b"}
        )
        assert crash_resp.status_code == 500

        # A non-object JSON file sharing the same stackHash must not break _find_pending
        exc_probe = ValueError("same hash probe")
        probe_hash = crash_reports._stack_hash(exc_probe)
        (pending_dir / f"000-{probe_hash}.json").write_text("[1, 2, 3]", encoding="utf-8")
        with ProfileScope("profile_b"):
            recorded = crash_reports.record_crash(exc_probe)
        assert recorded is not None and recorded.exists()

        # Add malformed pending JSON files to ensure they don't break list_pending
        (pending_dir / "000_non_dict.json").write_text("[1, 2, 3]", encoding="utf-8")
        (pending_dir / "001_bad_occ.json").write_text(
            json.dumps({"profile_id": "profile_b", "occurrences": "nan"}),
            encoding="utf-8",
        )

        resp_a = await client.get(
            "/api/feedback/crashes/pending", headers={"X-Profile-ID": "profile_a"}
        )
        resp_b = await client.get(
            "/api/feedback/crashes/pending", headers={"X-Profile-ID": "profile_b"}
        )

    assert resp_a.status_code == 200
    assert resp_b.status_code == 200
    assert resp_a.json()["reports"] == []
    reports_b = resp_b.json()["reports"]
    assert {r["message"] for r in reports_b} == {
        "unhandled profile B crash",
        "same hash probe",
    }

