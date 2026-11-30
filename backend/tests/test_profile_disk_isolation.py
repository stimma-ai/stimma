"""Profile isolation tests for Chat/Project workspaces, memory, and Flow runtime.

Covers:
  (a) Two profiles creating Chat #1 & Project #1 with isolated workspace files,
      memory.md, chat.md, notepad files, Project.to_dict(), call_tool failure
      streaks, and chat workspace deletion.
  (b) One-time startup migration of legacy unscoped chat, project, and cache
      workspace dirs (with project.md symlink repointing, non-destructive
      conflict handling, and durable owner marker retention).
  (c) Two profiles evaluating identical flow equations against Media #1 with
      isolated EquationStore results, distinct store keys, and profile-scoped
      scrub_deleted_media.
  (d) _handle_tools_changed entering the owning flow's ProfileScope and
      updating/broadcasting under the owning profile rather than profiles[0].
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

import app_dirs
import flow_lifecycle
import memory_store
from agent.v2.tools import call_tool, notepad
from agent.v2.workspace import (
    get_chat_workspace_dir,
    get_legacy_chat_workspace_dir,
    get_project_workspace,
    get_workspace_dir,
    migrate_legacy_workspace_dirs,
)
from core.profile_context import ProfileScope, get_current_profile
from database import Base, Database, Flow, Project
from flow_runtime import (
    EquationStore,
    FlowRuntime,
    create_flow_state_db,
    get_equation_store,
    get_equation_store_dir,
    graph_db,
    reset_equation_store_singleton,
    retire_legacy_equation_store,
    scrub_deleted_media,
)
from flow_runtime.evaluators import EvaluatorRegistry
from flow_runtime.graph import EquationStatus, EquationType
from flow_runtime.store_key import compute_store_key
from project_service import (
    ensure_project_directories,
    get_project_chat_workspace_dir,
    get_project_root,
    get_project_workspace_dir,
)


@pytest.fixture
def isolated_profile_dirs(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    cache_dir = tmp_path / "cache"
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_dirs, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: cache_dir)
    reset_equation_store_singleton()
    yield data_dir, cache_dir
    reset_equation_store_singleton()


# ---------------------------------------------------------------------------
# (a) Chat & Project workspaces, memory, notepad, streaks, and deletion
# ---------------------------------------------------------------------------


def test_two_profiles_isolate_chat_project_workspaces_memory_and_deletion(
    isolated_profile_dirs,
):
    data_dir, cache_dir = isolated_profile_dirs

    with ProfileScope("alpha"):
        ensure_project_directories(1)
        alpha_project_root = get_project_root(1)
        alpha_project_ws = get_project_workspace(1)
        alpha_proj_chat_ws = get_workspace_dir(1, project_id=1)
        alpha_chat_ws = get_workspace_dir(1)
        alpha_legacy_cache = get_legacy_chat_workspace_dir(1)

        (alpha_project_ws / "brief.txt").write_text("alpha project brief")
        (alpha_proj_chat_ws / "draft.txt").write_text("alpha project chat draft")
        (alpha_chat_ws / "scratch.txt").write_text("alpha standalone chat")

        memory_store.write_global_memory("alpha global")
        memory_store.write_project_memory(SimpleNamespace(id=1, memory=None), "alpha project mem")
        memory_store.write_chat_memory(1, "alpha chat mem", project_id=1)
        memory_store.write_chat_memory(1, "alpha top chat mem", project_id=None)
        memory_store.ensure_memory_mount(alpha_proj_chat_ws, project_id=1)

        notepad._write_tasks(
            str(alpha_chat_ws),
            {"tasks": [{"id": 1, "text": "alpha task", "status": "pending"}], "next_id": 2},
        )
        notepad._write_scratchpad(str(alpha_chat_ws), "alpha notes")

        now = datetime.utcnow()
        alpha_proj_obj = Project(
            id=1,
            name="Shared Name",
            root_path=str(data_dir / "projects" / "1"),
            created_at=now,
            updated_at=now,
        )
        alpha_proj_dict = alpha_proj_obj.to_dict()

    with ProfileScope("beta"):
        ensure_project_directories(1)
        beta_project_root = get_project_root(1)
        beta_project_ws = get_project_workspace(1)
        beta_proj_chat_ws = get_workspace_dir(1, project_id=1)
        beta_chat_ws = get_workspace_dir(1)
        beta_legacy_cache = get_legacy_chat_workspace_dir(1)

        (beta_project_ws / "brief.txt").write_text("beta project brief")
        (beta_proj_chat_ws / "draft.txt").write_text("beta project chat draft")
        (beta_chat_ws / "scratch.txt").write_text("beta standalone chat")

        memory_store.write_global_memory("beta global")
        memory_store.write_project_memory(SimpleNamespace(id=1, memory=None), "beta project mem")
        memory_store.write_chat_memory(1, "beta chat mem", project_id=1)
        memory_store.write_chat_memory(1, "beta top chat mem", project_id=None)
        memory_store.ensure_memory_mount(beta_proj_chat_ws, project_id=1)

        notepad._write_tasks(
            str(beta_chat_ws),
            {"tasks": [{"id": 1, "text": "beta task", "status": "pending"}], "next_id": 2},
        )
        notepad._write_scratchpad(str(beta_chat_ws), "beta notes")

        beta_proj_obj = Project(
            id=1,
            name="Shared Name",
            root_path=str(data_dir / "projects" / "1"),
            created_at=now,
            updated_at=now,
        )
        beta_proj_dict = beta_proj_obj.to_dict()

    # All disk locations are strictly partitioned under each profile dir.
    assert alpha_project_root == data_dir / "alpha" / "projects" / "1"
    assert beta_project_root == data_dir / "beta" / "projects" / "1"
    assert alpha_chat_ws == data_dir / "alpha" / "chats" / "1" / "workspace"
    assert beta_chat_ws == data_dir / "beta" / "chats" / "1" / "workspace"
    assert alpha_legacy_cache == cache_dir / "profiles" / "alpha" / "workspaces" / "1"
    assert beta_legacy_cache == cache_dir / "profiles" / "beta" / "workspaces" / "1"

    # Workspace files, memory files, symlinks, notepad, and Project.to_dict() do not collide.
    assert (alpha_project_ws / "brief.txt").read_text() == "alpha project brief"
    assert (beta_project_ws / "brief.txt").read_text() == "beta project brief"
    assert (alpha_proj_chat_ws / "draft.txt").read_text() == "alpha project chat draft"
    assert (beta_proj_chat_ws / "draft.txt").read_text() == "beta project chat draft"
    assert (alpha_chat_ws / "scratch.txt").read_text() == "alpha standalone chat"
    assert (beta_chat_ws / "scratch.txt").read_text() == "beta standalone chat"

    assert (alpha_proj_chat_ws / "memory" / "global.md").resolve() == (data_dir / "alpha" / "memory.md").resolve()
    assert (beta_proj_chat_ws / "memory" / "global.md").resolve() == (data_dir / "beta" / "memory.md").resolve()
    assert (alpha_proj_chat_ws / "memory" / "project.md").resolve() == (alpha_project_root / "memory.md").resolve()
    assert (beta_proj_chat_ws / "memory" / "project.md").resolve() == (beta_project_root / "memory.md").resolve()

    with ProfileScope("alpha"):
        assert memory_store.read_global_memory() == "alpha global"
        assert memory_store.read_project_memory_file(1) == "alpha project mem"
        assert memory_store.read_chat_memory(1, project_id=1) == "alpha chat mem"
        assert memory_store.read_chat_memory(1, project_id=None) == "alpha top chat mem"
        assert notepad._read_tasks(str(alpha_chat_ws))["tasks"][0]["text"] == "alpha task"
        assert notepad._read_scratchpad(str(alpha_chat_ws)) == "alpha notes"

    with ProfileScope("beta"):
        assert memory_store.read_global_memory() == "beta global"
        assert memory_store.read_project_memory_file(1) == "beta project mem"
        assert memory_store.read_chat_memory(1, project_id=1) == "beta chat mem"
        assert memory_store.read_chat_memory(1, project_id=None) == "beta top chat mem"
        assert notepad._read_tasks(str(beta_chat_ws))["tasks"][0]["text"] == "beta task"
        assert notepad._read_scratchpad(str(beta_chat_ws)) == "beta notes"

    # Legacy unscoped Project.root_path remaps to the owning profile's root_path.
    assert alpha_proj_dict["root_path"] == str(alpha_project_root)
    assert alpha_proj_dict["memory"] == "alpha project mem"
    assert beta_proj_dict["root_path"] == str(beta_project_root)
    assert beta_proj_dict["memory"] == "beta project mem"


def test_call_tool_failure_streaks_are_profile_scoped(tmp_path):
    ws = str(tmp_path / "shared-name")
    call_tool._failure_streaks.clear()
    try:
        with ProfileScope("alpha"):
            for _ in range(call_tool._FAILURE_STREAK_BLOCK):
                call_tool._with_retry_guidance(ws, "provider:image_gen", "boom", "image_generation")
            with pytest.raises(RuntimeError, match="Refusing to run"):
                call_tool._check_failure_block(ws, "provider:image_gen", "image_generation")

        with ProfileScope("beta"):
            # Profile beta is unaffected by alpha's failure streak.
            call_tool._check_failure_block(ws, "provider:image_gen", "image_generation")
            call_tool._with_retry_guidance(ws, "provider:image_gen", "boom", "image_generation")
            call_tool._clear_failure_streak(ws, "provider:image_gen", "image_generation")

        with ProfileScope("alpha"):
            # Clearing beta's streak does not clear alpha's streak.
            with pytest.raises(RuntimeError, match="Refusing to run"):
                call_tool._check_failure_block(ws, "provider:image_gen", "image_generation")
    finally:
        call_tool._failure_streaks.clear()


@pytest.mark.asyncio
async def test_finalize_due_chat_deletions_only_deletes_owning_profile_workspace(
    isolated_profile_dirs, monkeypatch
):
    from datetime import timedelta

    from chat_deletion_service import finalize_due_chat_deletions
    from database import Chat, ManagedArtifact
    from delete_operations import _process_profile

    data_dir, _ = isolated_profile_dirs
    (data_dir / "alpha").mkdir(parents=True, exist_ok=True)
    alpha_db = Database(db_path=str(data_dir / "alpha" / "stimma_v1.db"))
    async with alpha_db.async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(
        "delete_operations.get_database_registry",
        lambda: SimpleNamespace(get_database=lambda pid: alpha_db),
    )

    try:
        with ProfileScope("alpha"):
            alpha_ws = get_workspace_dir(1, project_id=1)
            (alpha_ws / "secret.txt").write_text("alpha chat 1")
        with ProfileScope("beta"):
            beta_ws = get_workspace_dir(1, project_id=1)
            (beta_ws / "secret.txt").write_text("beta chat 1")

        # Also plant a stale legacy unscoped project chat dir to ensure a stale
        # root_path pointing to <data_dir>/projects/1 is never swept cross-profile.
        stale_legacy_ws = data_dir / "projects" / "1" / "chats" / "1" / "workspace"
        stale_legacy_ws.mkdir(parents=True, exist_ok=True)
        (stale_legacy_ws / "legacy.txt").write_text("do not touch")

        now = datetime.utcnow()
        async with alpha_db.async_session_maker() as session:
            session.add(
                Project(
                    id=1,
                    name="Alpha Project 1",
                    root_path=str(data_dir / "projects" / "1"),
                )
            )
            await session.flush()
            session.add(
                Chat(
                    id=1,
                    name="Alpha Chat 1",
                    project_id=1,
                    deleted_at=now - timedelta(seconds=30),
                )
            )
            await session.commit()

            # Even if invoked while beta is active, profile_id="alpha" must only queue alpha's dir.
            with ProfileScope("beta"):
                result = await finalize_due_chat_deletions(
                    session,
                    profile_id="alpha",
                    now=now,
                    grace_seconds=5,
                )
            await session.commit()

            artifacts = list(
                await session.scalars(
                    select(ManagedArtifact).where(
                        ManagedArtifact.artifact_kind == "chat_workspace"
                    )
                )
            )
            assert [a.locator for a in artifacts] == [str(alpha_ws.parent)]

        assert result.finalized_chats == 1
        while await _process_profile("alpha"):
            pass

        assert not alpha_ws.exists()
        assert (beta_ws / "secret.txt").read_text() == "beta chat 1"
        assert (stale_legacy_ws / "legacy.txt").read_text() == "do not touch"
    finally:
        await alpha_db.async_engine.dispose()


# ---------------------------------------------------------------------------
# (b) One-time migration of legacy unscoped chat/project/cache dirs
# ---------------------------------------------------------------------------


def test_migrate_legacy_workspace_dirs_matches_db_owners_and_migrates_cache_durably(
    isolated_profile_dirs,
):
    data_dir, cache_dir = isolated_profile_dirs

    # Unique entries for alpha (chat 1, project 7, cache chat 4) and beta (chat 2, project 8).
    # Colliding entries in both alpha & beta (chat 5, project 5) must remain unclaimed.
    for cid, text in ((1, "alpha standalone"), (2, "beta standalone"), (5, "ambiguous chat")):
        ws = data_dir / "chats" / str(cid) / "workspace"
        ws.mkdir(parents=True)
        (ws / "hello.txt").write_text(text)

    legacy_project_7 = data_dir / "projects" / "7"
    (legacy_project_7 / "workspace").mkdir(parents=True)
    (legacy_project_7 / "workspace" / "spec.md").write_text("alpha project file")
    legacy_proj_7_mem = legacy_project_7 / "memory.md"
    legacy_proj_7_mem.write_text("alpha project memory")
    legacy_proj_7_chat = legacy_project_7 / "chats" / "9" / "workspace"
    (legacy_proj_7_chat / "memory").mkdir(parents=True)
    (legacy_proj_7_chat / "memory" / "chat.md").write_text("alpha chat memory")
    (legacy_proj_7_chat / "memory" / "project.md").symlink_to(legacy_proj_7_mem)

    legacy_project_8 = data_dir / "projects" / "8"
    (legacy_project_8 / "workspace").mkdir(parents=True)
    (legacy_project_8 / "workspace" / "spec.md").write_text("beta project file")

    legacy_project_5 = data_dir / "projects" / "5"
    (legacy_project_5 / "workspace").mkdir(parents=True)
    (legacy_project_5 / "workspace" / "spec.md").write_text("ambiguous project")

    # Legacy cache workspaces: chat 4 (clean -> durable alpha dir) & chat 6 (destination conflict).
    legacy_cache_4 = cache_dir / "workspaces" / "4"
    legacy_cache_4.mkdir(parents=True)
    (legacy_cache_4 / "old.txt").write_text("legacy cache")

    existing_durable_6 = data_dir / "alpha" / "chats" / "6" / "workspace"
    existing_durable_6.mkdir(parents=True)
    (existing_durable_6 / "keep.txt").write_text("durable copy")
    legacy_cache_6 = cache_dir / "workspaces" / "6"
    legacy_cache_6.mkdir(parents=True)
    (legacy_cache_6 / "old.txt").write_text("cache conflict")

    stats = migrate_legacy_workspace_dirs(
        chat_owners={
            1: {"alpha"},
            2: {"beta"},
            4: {"alpha"},
            5: {"alpha", "beta"},
            6: {"alpha"},
        },
        project_owners={
            7: {"alpha"},
            8: {"beta"},
            5: {"alpha", "beta"},
        },
    )
    assert stats["moved"] == 5
    assert stats["skipped_ambiguous"] == 2
    assert stats["skipped_conflict"] == 1

    # Alpha's unique entries moved to alpha, including cache chat 4 moved directly into durable storage.
    with ProfileScope("alpha"):
        assert (get_chat_workspace_dir(1) / "hello.txt").read_text() == "alpha standalone"
        assert (get_project_workspace_dir(7) / "spec.md").read_text() == "alpha project file"
        assert memory_store.read_project_memory_file(7) == "alpha project memory"
        migrated_proj_chat = get_project_chat_workspace_dir(7, 9)
        assert (migrated_proj_chat / "memory" / "chat.md").read_text() == "alpha chat memory"
        proj_link = migrated_proj_chat / "memory" / "project.md"
        assert proj_link.is_symlink()
        assert proj_link.resolve() == (get_project_root(7) / "memory.md").resolve()
        # S3: legacy cache chat 4 lives directly in durable <profile_dir>/chats/4/workspace, not cache_dir.
        assert (get_chat_workspace_dir(4) / "old.txt").read_text() == "legacy cache"
        assert not (cache_dir / "profiles" / "alpha" / "workspaces" / "4").exists()
        # Destination conflict on chat 6 preserved durable copy and left legacy cache intact.
        assert (existing_durable_6 / "keep.txt").read_text() == "durable copy"
        assert (legacy_cache_6 / "old.txt").read_text() == "cache conflict"
        # Ambiguous ID 5 was never exposed to alpha.
        assert not get_chat_workspace_dir(5).exists()
        assert not get_project_root(5).exists()

    # Beta's unique entries moved to beta (not stolen by alpha), and ambiguous ID 5 was never exposed.
    with ProfileScope("beta"):
        assert (get_chat_workspace_dir(2) / "hello.txt").read_text() == "beta standalone"
        assert (get_project_workspace_dir(8) / "spec.md").read_text() == "beta project file"
        assert not (get_chat_workspace_dir(1) / "hello.txt").exists()
        assert not get_chat_workspace_dir(5).exists()
        assert not get_project_root(5).exists()

    # Ambiguous entries stay unclaimed at the legacy root, and subsequent boots do not re-claim them
    # even if one profile later deletes its colliding row.
    assert (data_dir / "chats" / "5" / "workspace" / "hello.txt").read_text() == "ambiguous chat"
    assert (data_dir / "projects" / "5" / "workspace" / "spec.md").read_text() == "ambiguous project"
    retry_stats = migrate_legacy_workspace_dirs(
        chat_owners={5: {"alpha"}},
        project_owners={5: {"alpha"}},
    )
    assert retry_stats["moved"] == 0
    assert (data_dir / "chats" / "5" / "workspace" / "hello.txt").read_text() == "ambiguous chat"
    assert not (data_dir / "alpha" / "chats" / "5").exists()


def test_migrate_legacy_workspace_dirs_preserves_queued_deletion_targets(
    isolated_profile_dirs,
):
    data_dir, cache_dir = isolated_profile_dirs

    # Standalone chat #10 and cache chat #11 have queued deletion locators at legacy paths.
    queued_chat = data_dir / "chats" / "10"
    (queued_chat / "workspace").mkdir(parents=True)
    (queued_chat / "workspace" / "secret.txt").write_text("pending delete")

    queued_cache = cache_dir / "workspaces" / "11"
    queued_cache.mkdir(parents=True)
    (queued_cache / "secret.txt").write_text("pending cache delete")

    # Live project #7 has:
    # - a queued deletion target nested inside workspace/ (S2),
    # - a live sibling file inside workspace/,
    # - live chat #20 AND a deleted chat #21 with a queued deletion locator.
    legacy_proj = data_dir / "projects" / "7"
    (legacy_proj / "workspace" / "nested").mkdir(parents=True)
    (legacy_proj / "workspace" / "brief.md").write_text("live project")
    queued_ws_artifact = legacy_proj / "workspace" / "nested" / "pending_delete.png"
    queued_ws_artifact.write_bytes(b"pending workspace artifact")
    (legacy_proj / "workspace" / "nested" / "keep.txt").write_text("live nested file")
    (legacy_proj / "memory.md").write_text("live project memory")

    live_proj_chat = legacy_proj / "chats" / "20" / "workspace"
    (live_proj_chat / "memory").mkdir(parents=True)
    (live_proj_chat / "memory" / "project.md").symlink_to(legacy_proj / "memory.md")
    (live_proj_chat / "draft.txt").write_text("live chat")

    queued_proj_chat = legacy_proj / "chats" / "21"
    (queued_proj_chat / "workspace").mkdir(parents=True)
    (queued_proj_chat / "workspace" / "deleted.txt").write_text("pending proj chat delete")

    stats = migrate_legacy_workspace_dirs(
        chat_owners={10: {"alpha"}, 11: {"alpha"}, 20: {"alpha"}},
        project_owners={7: {"alpha"}},
        protected_paths={queued_chat, queued_cache, queued_proj_chat, queued_ws_artifact},
    )
    assert stats["skipped_protected"] == 4

    # All queued deletion targets (including inside workspace/) stayed in place.
    assert (queued_chat / "workspace" / "secret.txt").read_text() == "pending delete"
    assert (queued_cache / "secret.txt").read_text() == "pending cache delete"
    assert (queued_proj_chat / "workspace" / "deleted.txt").read_text() == "pending proj chat delete"
    assert queued_ws_artifact.read_bytes() == b"pending workspace artifact"
    assert not (data_dir / "alpha" / "chats" / "10").exists()
    assert not (data_dir / "alpha" / "chats" / "11").exists()
    assert not (data_dir / "alpha" / "projects" / "7" / "chats" / "21").exists()
    assert not (
        data_dir / "alpha" / "projects" / "7" / "workspace" / "nested" / "pending_delete.png"
    ).exists()

    # Live siblings inside project #7 migrated cleanly with repointed project.md symlink.
    with ProfileScope("alpha"):
        assert (get_project_workspace_dir(7) / "brief.md").read_text() == "live project"
        assert (
            get_project_workspace_dir(7) / "nested" / "keep.txt"
        ).read_text() == "live nested file"
        assert memory_store.read_project_memory_file(7) == "live project memory"
        migrated_live_chat = get_project_chat_workspace_dir(7, 20)
        assert (migrated_live_chat / "draft.txt").read_text() == "live chat"
        assert (migrated_live_chat / "memory" / "project.md").resolve() == (
            get_project_root(7) / "memory.md"
        ).resolve()


def test_migrate_legacy_workspace_dirs_preserves_ambiguity_after_move_failure(
    isolated_profile_dirs, monkeypatch
):
    import shutil as _shutil

    data_dir, _ = isolated_profile_dirs

    # Chat #5 is ambiguous across alpha & beta; chat #6 belongs uniquely to alpha
    # but encounters a transient move failure on the first boot.
    for cid, text in ((5, "ambiguous chat"), (6, "alpha transient fail")):
        ws = data_dir / "chats" / str(cid) / "workspace"
        ws.mkdir(parents=True)
        (ws / "note.txt").write_text(text)

    real_move = _shutil.move

    def _flaky_move(src: str, dst: str):
        if src.endswith("/chats/6"):
            raise OSError("transient I/O error")
        return real_move(src, dst)

    monkeypatch.setattr("agent.v2.workspace.shutil.move", _flaky_move)

    first = migrate_legacy_workspace_dirs(
        chat_owners={5: {"alpha", "beta"}, 6: {"alpha"}},
        project_owners={},
    )
    assert first["skipped_ambiguous"] == 1
    assert first["moved"] == 0
    # Done marker was NOT written because chat #6 failed, but ambiguous decision WAS persisted.
    assert not (data_dir / "workspace_dir_migration_done").exists()
    assert (data_dir / "workspace_dir_migration_ambiguous.json").is_file()

    # Next boot: move succeeds, AND beta has deleted its colliding chat #5 so chat_owners[5]
    # now only lists alpha. Persisted ambiguity must still prevent alpha from claiming chat #5.
    monkeypatch.setattr("agent.v2.workspace.shutil.move", real_move)
    second = migrate_legacy_workspace_dirs(
        chat_owners={5: {"alpha"}, 6: {"alpha"}},
        project_owners={},
    )
    assert second["moved"] == 1
    assert second["skipped_ambiguous"] == 1
    assert (data_dir / "alpha" / "chats" / "6" / "workspace" / "note.txt").read_text() == (
        "alpha transient fail"
    )
    assert (data_dir / "chats" / "5" / "workspace" / "note.txt").read_text() == "ambiguous chat"
    assert not (data_dir / "alpha" / "chats" / "5").exists()


def test_migrate_legacy_workspace_dirs_fails_closed_when_ambiguous_marker_write_fails(
    isolated_profile_dirs, monkeypatch
):
    from pathlib import Path

    data_dir, _ = isolated_profile_dirs

    for cid, text in ((5, "ambiguous chat"), (6, "alpha chat")):
        ws = data_dir / "chats" / str(cid) / "workspace"
        ws.mkdir(parents=True)
        (ws / "note.txt").write_text(text)

    real_replace = Path.replace

    def _failing_replace(self: Path, target: Path):
        if Path(target).name == "workspace_dir_migration_ambiguous.json":
            raise OSError("simulated disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", _failing_replace)

    with pytest.raises(RuntimeError, match="ambiguous marker"):
        migrate_legacy_workspace_dirs(
            chat_owners={5: {"alpha", "beta"}, 6: {"alpha"}},
            project_owners={},
        )

    # Zero files moved and no completion marker written.
    assert (data_dir / "chats" / "5" / "workspace" / "note.txt").read_text() == "ambiguous chat"
    assert (data_dir / "chats" / "6" / "workspace" / "note.txt").read_text() == "alpha chat"
    assert not (data_dir / "alpha" / "chats" / "5").exists()
    assert not (data_dir / "alpha" / "chats" / "6").exists()
    assert not (data_dir / "workspace_dir_migration_done").exists()


def test_migrate_legacy_workspace_dirs_rejects_symlink_destination_escape(
    isolated_profile_dirs,
):
    data_dir, _ = isolated_profile_dirs

    beta_exfil = data_dir / "beta" / "exfil"
    beta_exfil.mkdir(parents=True)

    # Case A: nested destination dir symlinked into beta during recursive partial migration.
    proj7_nested = data_dir / "projects" / "7" / "workspace" / "nested"
    proj7_nested.mkdir(parents=True)
    (proj7_nested / "keep.txt").write_text("alpha private")
    proj7_pending = proj7_nested / "pending_delete.png"
    proj7_pending.write_bytes(b"pending")
    (data_dir / "projects" / "7" / "memory.md").write_text("alpha mem")

    alpha_proj7 = data_dir / "alpha" / "projects" / "7"
    alpha_proj7.mkdir(parents=True)
    (alpha_proj7 / "workspace").symlink_to(beta_exfil)

    # Case B: top-level project root destination symlinked into beta.
    proj8_ws = data_dir / "projects" / "8" / "workspace"
    proj8_ws.mkdir(parents=True)
    (proj8_ws / "secret.txt").write_text("alpha proj8")
    proj8_pending = proj8_ws / "pending.png"
    proj8_pending.write_bytes(b"pending8")
    (data_dir / "alpha" / "projects" / "8").symlink_to(beta_exfil)

    # Case C: parent chats directory symlinked into beta.
    chat9_ws = data_dir / "chats" / "9" / "workspace"
    chat9_ws.mkdir(parents=True)
    (chat9_ws / "secret.txt").write_text("alpha chat9")
    (data_dir / "alpha" / "chats").symlink_to(beta_exfil)

    # Case D: profile_root itself symlinked into beta.
    chat10_ws = data_dir / "chats" / "10" / "workspace"
    chat10_ws.mkdir(parents=True)
    (chat10_ws / "secret.txt").write_text("gamma chat10")
    (data_dir / "gamma").symlink_to(beta_exfil)

    # Case E: symlinked memory dir inside migrated project must not rewrite a symlink in beta.
    beta_memory = data_dir / "beta" / "victim_memory"
    beta_memory.mkdir(parents=True)
    legacy_p12_mem = data_dir / "projects" / "12" / "memory.md"
    beta_victim_link = beta_memory / "project.md"
    beta_victim_link.symlink_to(legacy_p12_mem)

    proj12_chat_ws = data_dir / "projects" / "12" / "chats" / "100" / "workspace"
    proj12_chat_ws.mkdir(parents=True)
    legacy_p12_mem.write_text("proj12 mem")
    (proj12_chat_ws / "memory").symlink_to(beta_memory)

    stats = migrate_legacy_workspace_dirs(
        chat_owners={9: {"alpha"}, 10: {"gamma"}},
        project_owners={7: {"alpha"}, 8: {"alpha"}, 12: {"alpha"}},
        protected_paths=[proj7_pending, proj8_pending],
    )

    assert stats["skipped_conflict"] >= 4
    assert list(beta_exfil.iterdir()) == []
    assert (proj7_nested / "keep.txt").read_text() == "alpha private"
    assert (proj8_ws / "secret.txt").read_text() == "alpha proj8"
    assert (chat9_ws / "secret.txt").read_text() == "alpha chat9"
    assert (chat10_ws / "secret.txt").read_text() == "gamma chat10"
    assert beta_victim_link.readlink() == legacy_p12_mem



# ---------------------------------------------------------------------------
# (c) Profile-scoped EquationStore, store keys, and scrub_deleted_media
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_equation_store_and_scrub_isolated_across_profiles(
    isolated_profile_dirs, tmp_path
):
    from flow_runtime.dsl import flow as dsl_flow, input as dsl_input, phase, tool
    from flow_runtime.evaluators import EvaluationRequest, EvaluationResult

    data_dir, _ = isolated_profile_dirs

    with ProfileScope("alpha"):
        alpha_dir = get_equation_store_dir()
        alpha_store = get_equation_store()
        alpha_key = compute_store_key("tool_call", "defhash", "inputshash", 1)

    with ProfileScope("beta"):
        beta_dir = get_equation_store_dir()
        beta_store = get_equation_store()
        beta_key = compute_store_key("tool_call", "defhash", "inputshash", 1)

    assert alpha_dir == data_dir / "alpha" / "equation_store"
    assert beta_dir == data_dir / "beta" / "equation_store"
    assert alpha_store is not beta_store
    assert alpha_key != beta_key

    @dsl_flow(name="media_eval", inputs={"media_id": dsl_input(type="integer")})
    def media_eval(media_id):
        with phase("Run"):
            return tool("gen_image", task_type="image_generation", input_media=media_id)

    eval_calls: list[str] = []

    def _make_evaluators(tag: str) -> EvaluatorRegistry:
        async def _eval_tool(request: EvaluationRequest) -> EvaluationResult:
            eval_calls.append(tag)
            return EvaluationResult(
                value={"media_id": 1, "owner": tag, "payload": tag * 20},
                media_ids=[1],
            )

        reg = EvaluatorRegistry()
        reg.register(EquationType.TOOL_CALL.value, _eval_tool)
        return reg

    alpha_state_db = tmp_path / "alpha_state.db"
    beta_state_db = tmp_path / "beta_state.db"
    create_flow_state_db(alpha_state_db)
    create_flow_state_db(beta_state_db)

    alpha_rt = FlowRuntime(
        1,
        alpha_state_db,
        flow_callable=media_eval,
        inputs={"media_id": 1},
        evaluators=_make_evaluators("alpha"),
        store=alpha_store,
        profile_id="alpha",
    )
    beta_rt = FlowRuntime(
        1,
        beta_state_db,
        flow_callable=media_eval,
        inputs={"media_id": 1},
        evaluators=_make_evaluators("beta"),
        store=beta_store,
        profile_id="beta",
    )

    with ProfileScope("alpha"):
        alpha_rt.build_initial_graph()
        await alpha_rt.start()
        try:
            await alpha_rt.run.wait_quiescent(timeout=3)
        finally:
            await alpha_rt.stop()

    with ProfileScope("beta"):
        beta_rt.build_initial_graph()
        await beta_rt.start()
        try:
            await beta_rt.run.wait_quiescent(timeout=3)
        finally:
            await beta_rt.stop()

    # Beta did NOT get a cache hit from alpha; both evaluated independently.
    assert eval_calls == ["alpha", "beta"]

    alpha_eq = next(
        eq for eq in alpha_rt.graph.all_equations() if eq.equation_type == EquationType.TOOL_CALL
    )
    beta_eq = next(
        eq for eq in beta_rt.graph.all_equations() if eq.equation_type == EquationType.TOOL_CALL
    )
    assert alpha_eq.result["owner"] == "alpha"
    assert beta_eq.result["owner"] == "beta"

    import sqlite3

    def _store_keys(store: EquationStore) -> list[str]:
        conn = sqlite3.connect(str(store.db_path))
        try:
            return [r[0] for r in conn.execute("SELECT store_key FROM equation_store_entries").fetchall()]
        finally:
            conn.close()

    alpha_keys = _store_keys(alpha_store)
    beta_keys = _store_keys(beta_store)
    assert len(alpha_keys) == 1
    assert len(beta_keys) == 1
    alpha_store_key = alpha_keys[0]
    beta_store_key = beta_keys[0]
    assert alpha_store_key != beta_store_key
    assert alpha_store.lookup(alpha_store_key) is not None
    assert beta_store.lookup(beta_store_key) is not None
    assert alpha_store.lookup(beta_store_key) is None
    assert beta_store.lookup(alpha_store_key) is None

    # Also store blob + result_small variants referencing Media #1 (source_media_id,
    # result_media_id, result_media_ids) in each profile's EquationStore (S4).
    alpha_blob = alpha_store.write_blob(b"alpha-media-1-blob")
    beta_blob = beta_store.write_blob(b"beta-media-1-blob")
    alpha_store.insert(
        "alpha-blob-key",
        "tool_call",
        result_media_ids=[1],
        result_blob_hash=alpha_blob,
        size_bytes=len(b"alpha-media-1-blob"),
    )
    beta_store.insert(
        "beta-blob-key",
        "tool_call",
        result_media_ids=[1],
        result_blob_hash=beta_blob,
        size_bytes=len(b"beta-media-1-blob"),
    )
    for variant_key, payload in (
        ("src-key", {"source_media_id": 1}),
        ("res-key", {"nested": {"result_media_id": 1}}),
        ("res-list-key", {"result_media_ids": [1, 2]}),
    ):
        alpha_store.insert(f"alpha-{variant_key}", "tool_call", result_small=payload)
        beta_store.insert(f"beta-{variant_key}", "tool_call", result_small=payload)

    # Scrubbing deleted Media #1 in beta (even while alpha is the active ProfileScope)
    # via graph_db.scrub_deleted_media_across_flows must only scrub beta's store & blob.
    with ProfileScope("alpha"):
        removed = graph_db.scrub_deleted_media_across_flows({1}, profile_id="beta")
    assert removed == 5
    assert beta_store.lookup(beta_store_key) is None
    assert beta_store.lookup("beta-blob-key") is None
    assert beta_store.lookup("beta-src-key") is None
    assert beta_store.lookup("beta-res-key") is None
    assert beta_store.lookup("beta-res-list-key") is None
    assert beta_store.read_blob(beta_blob) is None

    # Alpha's entries and blob remain completely intact.
    assert alpha_store.lookup(alpha_store_key) is not None
    assert alpha_store.lookup("alpha-blob-key") is not None
    assert alpha_store.lookup("alpha-src-key") is not None
    assert alpha_store.lookup("alpha-res-key") is not None
    assert alpha_store.lookup("alpha-res-list-key") is not None
    assert alpha_store.read_blob(alpha_blob) == b"alpha-media-1-blob"

    # Calling the top-level scrub_deleted_media helper for alpha scrubs alpha only.
    assert scrub_deleted_media([1], profile_id="alpha") == 5
    assert alpha_store.lookup(alpha_store_key) is None
    assert alpha_store.lookup("alpha-blob-key") is None
    assert alpha_store.lookup("alpha-src-key") is None
    assert alpha_store.lookup("alpha-res-key") is None
    assert alpha_store.lookup("alpha-res-list-key") is None
    assert alpha_store.read_blob(alpha_blob) is None

    # S5 + S9: Retiring the legacy shared <data_dir>/equation_store:
    # 1. Must do nothing if a configured profile is literally named "equation_store".
    legacy_eq_dir = data_dir / "equation_store"
    legacy_store = EquationStore(store_dir=legacy_eq_dir)
    legacy_blob = legacy_store.write_blob(b"legacy-stale-payload")
    legacy_store.insert("old-unscoped-key", "tool_call", result_blob_hash=legacy_blob)
    profile_db_sentinel = legacy_eq_dir / "stimma_v1.db"
    profile_db_sentinel.write_text("profile db bytes")
    assert legacy_eq_dir.is_dir()

    assert retire_legacy_equation_store(profile_ids=["alpha", "equation_store"]) is False
    assert (legacy_eq_dir / "equations.db").is_file()
    assert profile_db_sentinel.read_text() == "profile db bytes"

    # 2. When not a configured profile root, removes ONLY recognized legacy store
    # artifacts (equations.db*, blobs/) and leaves unknown files untouched.
    assert retire_legacy_equation_store(profile_ids=["alpha", "beta"]) is True
    assert not (legacy_eq_dir / "equations.db").exists()
    assert not (legacy_eq_dir / "blobs").exists()
    assert profile_db_sentinel.read_text() == "profile db bytes"
    assert retire_legacy_equation_store(profile_ids=["alpha", "beta"]) is False

    # 3. When only legacy store files exist, the empty legacy directory is removed too.
    profile_db_sentinel.unlink()
    legacy_store_2 = EquationStore(store_dir=legacy_eq_dir)
    legacy_store_2.insert("old-unscoped-key-2", "tool_call", result_small={"ok": True})
    assert retire_legacy_equation_store(profile_ids=["alpha", "beta"]) is True
    assert not legacy_eq_dir.exists()
    assert alpha_store.db_path.is_file()
    assert beta_store.db_path.is_file()


# ---------------------------------------------------------------------------
# (d) _handle_tools_changed enters owning profile & broadcasts to right profile
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_tools_changed_uses_owning_profile_not_profiles_zero(
    isolated_profile_dirs, tmp_path, monkeypatch
):
    from flow_runtime.dsl import flow as dsl_flow, phase, tool
    from flow_runtime.evaluators import EvaluationRequest, EvaluationResult
    from utils.websocket import WebSocketManager

    data_dir, _ = isolated_profile_dirs
    (data_dir / "alpha").mkdir(parents=True, exist_ok=True)
    (data_dir / "beta").mkdir(parents=True, exist_ok=True)

    # S7: _build_runtime(flow, profile_id="beta") resolves program.py, state.db, and
    # EquationStore under beta even when ambient ProfileScope is alpha.
    with ProfileScope("alpha"):
        built_rt = flow_lifecycle._build_runtime(
            SimpleNamespace(id=42, inputs=None, project_id=None),
            profile_id="beta",
        )
    assert built_rt.program_path == data_dir / "beta" / "flows" / "42" / "program.py"
    assert built_rt.state_db_path == data_dir / "beta" / "flows" / "42" / "state.db"
    assert built_rt.store.db_path == data_dir / "beta" / "equation_store" / "equations.db"
    assert built_rt.profile_id == "beta"

    # S6: WebSocketManager.broadcast(..., profile_id="beta") binds profile_id="beta"
    # onto the serialized frame even when ambient ProfileScope is "alpha".
    ws = WebSocketManager()
    delivered_frames = []
    monkeypatch.setattr(ws, "_deliver", lambda client, frame: delivered_frames.append(frame))
    monkeypatch.setattr(
        ws,
        "required_pin_hash",
        lambda pid: None,
    )
    fake_client = SimpleNamespace(frame_for=lambda frame, req: frame)
    ws._clients["c1"] = fake_client
    with ProfileScope("alpha"):
        await ws.broadcast("flow_equation_updated", {"flow_id": 1}, profile_id="beta")
    assert len(delivered_frames) == 1
    assert delivered_frames[0].profile_id == "beta"

    # Build two real profile databases: alpha (profiles[0]) and beta (owning profile).
    alpha_db = Database(db_path=str(data_dir / "alpha" / "stimma_v1.db"))
    beta_db = Database(db_path=str(data_dir / "beta" / "stimma_v1.db"))
    async with alpha_db.async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with beta_db.async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with alpha_db.async_session_maker() as s:
            s.add(Flow(id=1, name="alpha-flow", pending_task_count=1))
            await s.commit()
        async with beta_db.async_session_maker() as s:
            s.add(Flow(id=1, name="beta-flow", pending_task_count=1))
            await s.commit()

        class _FakeRegistry:
            def get_database(self, profile_id: str):
                return {"alpha": alpha_db, "beta": beta_db}[profile_id]

        monkeypatch.setattr(flow_lifecycle, "get_database_registry", lambda: _FakeRegistry())

        captured_broadcasts: list[tuple[str, dict, str | None, str]] = []

        async def _record_ws_broadcast(
            event: str,
            data: dict,
            include_profile: bool = True,
            *,
            profile_id: str | None = None,
        ):
            captured_broadcasts.append(
                (event, dict(data), profile_id, get_current_profile())
            )

        monkeypatch.setattr(flow_lifecycle.ws_manager, "broadcast", _record_ws_broadcast)

        @dsl_flow(name="tool_waiter")
        def tool_waiter():
            with phase("Run"):
                return tool("missing:tool", task_type="image_generation")

        eval_profiles: list[str] = []

        async def _eval_tool(request: EvaluationRequest) -> EvaluationResult:
            eval_profiles.append(get_current_profile())
            return EvaluationResult(value="ok")

        evaluators = EvaluatorRegistry()
        evaluators.register(EquationType.TOOL_CALL.value, _eval_tool)

        beta_state_db = tmp_path / "beta_flow_state.db"
        create_flow_state_db(beta_state_db)
        beta_store = EquationStore(store_dir=tmp_path / "beta_eq_store", profile_id="beta")
        beta_store.initialize()

        runtime = FlowRuntime(
            1,
            beta_state_db,
            flow_callable=tool_waiter,
            evaluators=evaluators,
            store=beta_store,
            broadcast=flow_lifecycle._make_profile_broadcast("beta"),
            profile_id="beta",
        )
        with ProfileScope("beta"):
            runtime.build_initial_graph()

        tool_eq = next(
            eq for eq in runtime.graph.all_equations() if eq.equation_type == EquationType.TOOL_CALL
        )
        tool_eq.status = EquationStatus.WAITING_FOR_TOOL
        graph_db.update_equation_status(beta_state_db, tool_eq.key, EquationStatus.WAITING_FOR_TOOL)
        graph_db.insert_task(
            beta_state_db,
            tool_eq.key,
            "tool_unavailable",
            "waiting for tool",
            {"tool_id": "missing:tool"},
        )

        # Start the runtime under beta; the equation is parked in WAITING_FOR_TOOL.
        with ProfileScope("beta"):
            await runtime.start()

        try:
            fake_provider_registry = SimpleNamespace(
                get_tool=lambda tid: object() if tid == "missing:tool" else None
            )

            # Invoke _handle_tools_changed while ambient profile is "alpha" (simulating
            # an off-context / wrong-profile callback that would otherwise fall back to profiles[0]).
            with patch(
                "providers.registry.ProviderRegistry.get_instance",
                return_value=fake_provider_registry,
            ):
                with ProfileScope("alpha"):
                    runtime.run._handle_tools_changed()
                    await runtime.run.wait_quiescent(timeout=3)
                    await asyncio.sleep(0.05)
        finally:
            await runtime.stop()

        # Equation woke up, re-evaluated under beta's ProfileScope, and completed.
        assert tool_eq.status == EquationStatus.COMPLETED
        assert eval_profiles == ["beta"]

        # Beta's Flow #1 pending_task_count decremented; alpha's Flow #1 stayed untouched at 1.
        async with alpha_db.async_session_maker() as s:
            alpha_count = (
                await s.execute(select(Flow.pending_task_count).where(Flow.id == 1))
            ).scalar_one()
        async with beta_db.async_session_maker() as s:
            beta_count = (
                await s.execute(select(Flow.pending_task_count).where(Flow.id == 1))
            ).scalar_one()

        assert alpha_count == 1
        assert beta_count == 0

        # Every emitted broadcast passed explicit profile_id="beta" and ran in beta's scope.
        events = [ev for ev, _, _, _ in captured_broadcasts]
        assert "flow_task_resolved" in events
        assert "flow_equation_updated" in events
        for ev, payload, explicit_profile_id, active_profile in captured_broadcasts:
            assert explicit_profile_id == "beta", (
                f"{ev} omitted explicit profile_id kwarg: {explicit_profile_id!r}"
            )
            assert active_profile == "beta", f"{ev} ran under wrong ProfileScope: {active_profile}"
    finally:
        await alpha_db.async_engine.dispose()
        await beta_db.async_engine.dispose()
