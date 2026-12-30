"""Synthetic lifecycle proof. All profile databases and payloads are disposable."""
import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from agent.v2.tools.library import resolve_or_import_input_file
from agent.v2.tools.show import _apply_show_disposition
from agent_media_retention import collect_settled_inputs, input_call
from asset_service import create_asset_from_media
from chat_deletion_service import finalize_due_chat_deletions
from database import Chat, DeleteOperationItem, MediaItem, MediaLineage, MediaOwner
from delete_operations import _process_profile, queue_released_media
from tests.helpers.media import create_media_item, generate_test_image


async def drain_deletions():
    for _ in range(100):
        if not await _process_profile("default"):
            return
    raise AssertionError("Synthetic deletion queue did not drain")


async def owners(session, mid):
    return set((await session.execute(select(MediaOwner.root_kind, MediaOwner.root_id).where(
        MediaOwner.media_id == mid, MediaOwner.deleted_at.is_(None)))).all())


async def test_concurrent_calls_release_only_their_lease(generation_db_session, tmp_path):
    path = tmp_path / "concurrent.png"
    generate_test_image(path, color=(4, 7, 9))
    ready, leave = asyncio.Event(), asyncio.Event()

    async def work():
        async with input_call():
            async with generation_db_session() as s:
                mid = await resolve_or_import_input_file(s, str(path), tmp_path)
            ready.set()
            await leave.wait()
        return mid

    first = asyncio.create_task(work())
    try:
        async with input_call():
            async with generation_db_session() as s:
                mid = await resolve_or_import_input_file(s, str(path), tmp_path)
            await ready.wait()
            async with generation_db_session() as s:
                assert len(await owners(s, mid)) == 2
        async with generation_db_session() as s:
            assert len(await owners(s, mid)) == 1
            assert (await s.get(MediaItem, mid)).deletion_pending_at is None
    finally:
        leave.set()
        other = await first
    assert other == mid
    async with generation_db_session() as s:
        media = await s.get(MediaItem, mid)
        assert media.deletion_pending_at
        managed_path = Path(media.file_path)
        await collect_settled_inputs(s, startup=True)
        await s.commit()
        assert len(list(await s.scalars(select(DeleteOperationItem.operation_id).where(
            DeleteOperationItem.media_id == mid)))) == 1
    await drain_deletions()
    async with generation_db_session() as s:
        assert await s.get(MediaItem, mid) is None
        assert not managed_path.exists()
        assert path.exists()


async def test_jobs_retries_results_and_last_dependency(generation_queue, generation_db_session, tmp_path):
    from database import GenerationJob

    path = tmp_path / "retry.png"
    generate_test_image(path, color=(19, 20, 21))
    async with input_call():
        async with generation_db_session() as s:
            mid = await resolve_or_import_input_file(s, str(path), tmp_path)
            ordinary = await create_media_item(s)
            ordinary_id = ordinary.id
        job_id = await generation_queue.submit_job(
            generator_name="test", model_name="test-model", folder_path=str(tmp_path),
            tool_id="test:text-to-image:test-model", parameters={"input_media_ids": [mid, ordinary_id]},
        )
    async with generation_db_session() as s:
        job = await s.get(GenerationJob, job_id)
        job.status = "failed"
        await s.commit()
        for state in ("failed", "queued", "processing"):
            job.status = state
            await s.flush()
            await collect_settled_inputs(s)
            assert await owners(s, mid) == {("agent_input_job", str(job_id))}
        outputs = []
        for _ in range(2):
            output = await create_media_item(s)
            outputs.append(output.id)
            for n, source in enumerate((mid, ordinary_id)):
                s.add(MediaLineage(media_id=output.id, source_media_id=source, source_order=n, task_type="edit"))
        job.status = "completed"
        await s.flush()
        await collect_settled_inputs(s)
        assert await owners(s, mid) == {("agent_input_result", str(i)) for i in outputs}
        assert not await owners(s, ordinary_id)
        await queue_released_media(s, [outputs[0], ordinary_id])
        await s.commit()
    await drain_deletions()
    async with generation_db_session() as s:
        await collect_settled_inputs(s)
        assert await owners(s, mid) == {("agent_input_result", str(outputs[1]))}
        assert await s.get(MediaItem, ordinary_id) is None
        await queue_released_media(s, [outputs[1]])
        await s.commit()
    await drain_deletions()
    async with generation_db_session() as s:
        await collect_settled_inputs(s)
        await collect_settled_inputs(s)
        assert (await s.get(MediaItem, mid)).deletion_pending_at is not None
        await s.commit()


async def test_interrupted_preparation_preserves_independent_asset(generation_db_session, tmp_path):
    for independently_owned in (True, False):
        path = tmp_path / f"restart-{independently_owned}.png"
        generate_test_image(path, color=(int(independently_owned), 3, 8))
        async with generation_db_session() as s:
            # Standalone call represents a process that never runs its finally.
            mid = await resolve_or_import_input_file(s, str(path), tmp_path)
            if independently_owned:
                await create_asset_from_media(s, media_id=mid)
                await s.commit()
        async with generation_db_session() as s:
            await collect_settled_inputs(s, startup=True)
            await collect_settled_inputs(s, startup=True)
            assert ((await s.get(MediaItem, mid)).deletion_pending_at is None) == independently_owned
            await s.commit()


async def test_unshown_drafts_and_promoted_member_survive_correctly(generation_db_session, tmp_path):
    from agent.v2.code_runtime import StimmaSDK
    from agent.v2.tools.create_layout import create_layout
    from agent.v2.tools.create_svg import create_svg
    async with generation_db_session() as s:
        chat = Chat(name="Drafts")
        s.add(chat)
        await s.commit()
        ctx = dict(session=s, chat_id=chat.id, workspace_dir=tmp_path)
        layout = json.loads(await create_layout(html="<p>Draft</p>", **ctx))["media_id"]
        svg = json.loads(await create_svg(svg='<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>', **ctx))["media_id"]
        sdk = StimmaSDK(**ctx, project_workspace_dir=None, interrupt_checker=lambda: False)
        draft = sdk.packages.new("Draft")
        generate_test_image(tmp_path / "member.png")
        await draft.add_member("member.png")
        member = draft._builder.members[0].media.id
        async with generation_db_session() as reader:
            for mid in (layout, svg, member):
                assert await owners(reader, mid) == {("chat", str(chat.id))}
        draft.set_cover("<h1>Example</h1>")
        package = await draft.save()
        await _apply_show_disposition(session=s, chat_id=chat.id, media_ids=[package, svg], role="final")
        chat.deleted_at = datetime.utcnow() - timedelta(minutes=1)
        await s.commit()
        await finalize_due_chat_deletions(s, profile_id="default", now=datetime.utcnow(), grace_seconds=0)
        assert (await s.get(MediaItem, layout)).deletion_pending_at
        for mid in (package, svg, member):
            assert (await s.get(MediaItem, mid)).deletion_pending_at is None
            assert await owners(s, mid)


def test_upgrade_reconciles_only_evidenced_owners(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, text as sa_text
    from sqlalchemy.orm import Session
    from database import ChatItem, GenerationJob
    from utils.migrations import get_alembic_config

    dbfile = tmp_path / "previous.db"
    config = get_alembic_config(str(dbfile))
    command.upgrade(config, "retirestp01")
    engine = create_engine(f"sqlite:///{dbfile}")
    with Session(engine) as s:
        # Chats and media go in as plain rows: the models may have columns added after this revision.
        def add_chat(name):
            return s.execute(sa_text("INSERT INTO chats (name, created_at, updated_at) "
                                     "VALUES (:name, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                             {"name": name}).lastrowid
        chat_id = add_chat("Historical")
        def media(name, source, **meta):
            return s.execute(sa_text(
                "INSERT INTO media_items (file_path, file_hash, file_size, file_format, width, height, megapixels,"
                " indexed_date, file_unavailable, generation_metadata)"
                " VALUES (:path, :name, 1, 'png', 1, 1, 0.000001, CURRENT_TIMESTAMP, 0, :meta)"),
                {"path": str(tmp_path / name), "name": name, "meta": json.dumps({"source": source, **meta})}).lastrowid
        source = media("input", "agent_v2_tool_input")
        result = media("result", "generated", source_inputs=[{"media_id": source}])
        implicit = media("ambiguous-input", "agent_v2_tool_input")
        draft = media("layout", "agent_v2_create_layout")
        ambiguous = media("unknown", "agent_v2_run_code")
        job = GenerationJob(status="failed", generator_type="test", generator_name="test",
                            model_name="test", folder_path=str(tmp_path),
                            parameters=json.dumps({"input_media_ids": [source], "input_videos": ["media:²", "media:" + "9" * 5000]}))
        s.add_all([job, ChatItem(chat_id=chat_id, item_type="tool_call", tool_call_id="one", tool_name="create_layout"),
                   ChatItem(chat_id=chat_id, item_type="tool_result", tool_call_id="one",
                            tool_result=json.dumps({"media_id": draft}))])
        s.flush()
        other_id = add_chat("Also shown here")
        s.add(MediaOwner(media_id=draft, root_kind="chat", root_id=str(other_id), role="intermediate"))
        job_id = job.id
        s.commit()
    command.upgrade(config, "head")
    with Session(engine) as s:
        edges = set(s.execute(select(MediaOwner.media_id, MediaOwner.root_kind, MediaOwner.root_id)).all())
        assert edges == {(draft, "chat", str(other_id)), (draft, "chat", str(chat_id)), (source, "agent_input_job", str(job_id)),
                         (source, "agent_input_result", str(result))}
        for mid in (implicit, ambiguous):
            assert s.get(MediaItem, mid).deletion_pending_at is None
    engine.dispose()


async def test_terminal_failure_releases_input_when_retry_window_closes(
    generation_queue, generation_db_session, tmp_path,
):
    from database import GenerationJob
    path = tmp_path / "failed.png"
    generate_test_image(path, color=(38, 29, 1))
    async with input_call():
        async with generation_db_session() as s:
            mid = await resolve_or_import_input_file(s, str(path), tmp_path)
        job_id = await generation_queue.submit_job(
            generator_name="test", model_name="test-model", folder_path=str(tmp_path),
            tool_id="test:text-to-image:test-model", parameters={"mask": f"media:{mid}"},
        )
    async with generation_db_session() as s:
        job = await s.get(GenerationJob, job_id)
        job.status = "failed"
        job.completed_at = datetime.utcnow() - timedelta(days=30)
        await s.commit()
    await generation_queue.purge_failed_and_cancelled_jobs()
    await generation_queue.purge_failed_and_cancelled_jobs()
    async with generation_db_session() as s:
        assert await s.get(GenerationJob, job_id) is None
        assert not await owners(s, mid)
        assert (await s.get(MediaItem, mid)).deletion_pending_at


async def test_queue_transfers_input_to_actual_generated_output(
    generation_queue, generation_db_session, tmp_path,
):
    from database import GenerationJob
    path = tmp_path / "generate.png"
    generate_test_image(path, color=(42, 2, 12))
    async with input_call():
        async with generation_db_session() as s:
            mid = await resolve_or_import_input_file(s, str(path), tmp_path)
        job_id = await generation_queue.submit_job(
            generator_name="test", model_name="test-model", folder_path=str(tmp_path),
            tool_id="test:text-to-image:test-model", parameters={"prompt": "test", "input_media_ids": [mid]},
        )
    async with generation_db_session() as s:
        job = await s.get(GenerationJob, job_id)
    await generation_queue._process_job(job, "default")
    await generation_queue._await_finalizers()
    async with generation_db_session() as s:
        job = await s.get(GenerationJob, job_id)
        assert job.status == "completed", job.error
        assert await owners(s, mid) == {("agent_input_result", str(job.result_media_id))}


async def test_explicit_implicit_id_is_retained_and_copied_result_keeps_canonical_dependency(generation_db_session, tmp_path):
    from agent_media_retention import retain_resolved_inputs
    from agent.v2.tools.library import save_workspace_file
    path = tmp_path / "explicit.png"
    generate_test_image(path, color=(19, 44, 71))
    output = tmp_path / "copy.png"
    generate_test_image(output, color=(44, 33, 11))
    async with generation_db_session() as s:
        async with input_call():
            source = await resolve_or_import_input_file(s, str(path), tmp_path)
            async with input_call():
                await retain_resolved_inputs(s, {"inspired_by_media_id": source})
                assert len(await owners(s, source)) == 1
                await retain_resolved_inputs(s, {"mask": f"media:{source}"})
                assert len(await owners(s, source)) == 2
                saved = await save_workspace_file(
                    s, str(output), tmp_path, None, materialize_asset=True,
                    provenance={"source_inputs": [{"media_id": source, "role": "keyframe"}]},
                )
                result = json.loads(saved)["media_id"]
                inspired = await create_media_item(s)
                s.add(MediaLineage(media_id=inspired.id, source_media_id=source, source_order=0,
                                   relationship_type="inspired", task_type="edit"))
                await s.commit()
        assert await owners(s, source) == {("agent_input_result", str(result))}


async def test_purge_collects_owner_committed_after_candidate_reads(generation_db_session, tmp_path, monkeypatch):
    from sqlalchemy.sql.dml import Delete
    from agent_media_retention import retain_chat_draft

    async with generation_db_session() as purge:
        chat = Chat(name="Racing draft", deleted_at=datetime.utcnow() - timedelta(minutes=1))
        purge.add(chat)
        await purge.commit()
        chat_id = chat.id
        late = []
        scalars = purge.scalars

        async def insert_before_release(statement, *args, **kwargs):
            if isinstance(statement, Delete) and statement.table.name == "media_owners" and not late:
                async with generation_db_session() as writer:
                    item = await create_media_item(writer, file_path=tmp_path / "late.png")
                    await retain_chat_draft(writer, item.id, chat_id)
                    await writer.commit()
                    late.append(item.id)
            return await scalars(statement, *args, **kwargs)

        monkeypatch.setattr(purge, "scalars", insert_before_release)
        await finalize_due_chat_deletions(purge, profile_id="default", now=datetime.utcnow(), grace_seconds=0)
        assert len(late) == 1
        assert (await purge.get(MediaItem, late[0])).deletion_pending_at


async def test_chat_purge_preserves_legacy_editor_source(generation_db_session, tmp_path):
    from agent_media_retention import retain_chat_draft
    async with generation_db_session() as s:
        chat = Chat(name="Old edit", deleted_at=datetime.utcnow() - timedelta(minutes=1))
        s.add(chat)
        await s.flush()
        draft = await create_media_item(s)
        await retain_chat_draft(s, draft.id, chat.id)
        edited = await create_media_item(s, file_path=tmp_path / "edited.png")
        edited.has_editor_sidecar = True
        Path(f"{edited.file_path}.stimmaedit.json").write_text(json.dumps({"source_media_id": draft.id}))
        await s.commit()
        result = await finalize_due_chat_deletions(s, profile_id="default", now=datetime.utcnow(), grace_seconds=0)
        assert result.finalized_chats == 1
        assert not await owners(s, draft.id)
        assert (await s.get(MediaItem, draft.id, populate_existing=True)).deletion_pending_at is None


async def test_picker_input_leases_follow_tool_schema(generation_queue, generation_db_session, tmp_path, monkeypatch):
    from providers.registry import ProviderRegistry
    from agent_media_retention import retain_resolved_inputs
    tool_id = "test:text-to-image:test-model"
    _, tool = ProviderRegistry.get_instance().get_tool(tool_id)
    schema = {"properties": {"first_frame": {"x-control": "video_frame_picker"}}}
    monkeypatch.setattr(tool, "parameter_schema", schema)
    path = tmp_path / "picker.png"
    generate_test_image(path, color=(3, 4, 9))
    async with input_call():
        async with generation_db_session() as s:
            source = await resolve_or_import_input_file(s, str(path), tmp_path)
            params = {"first_frame": f"media:{source}"}
            async with input_call():
                await retain_resolved_inputs(s, params, schema)
                assert len(await owners(s, source)) == 2
                job = await generation_queue.submit_job(generator_name="test", model_name="test-model",
                    folder_path=str(tmp_path), tool_id=tool_id, parameters=params)
    async with generation_db_session() as s:
        assert await owners(s, source) == {("agent_input_job", str(job))}


async def test_chat_releasing_editor_and_source_collects_in_dependency_order(generation_db_session, tmp_path, monkeypatch):
    from agent_media_retention import retain_chat_draft
    async with generation_db_session() as s:
        chat = Chat(name="Both released", deleted_at=datetime.utcnow() - timedelta(minutes=1))
        s.add(chat)
        await s.flush()
        source = await create_media_item(s, file_path=tmp_path / "source.png")
        edit = await create_media_item(s, file_path=tmp_path / "draft-edit.png")
        edit.has_editor_sidecar = True
        Path(f"{edit.file_path}.stimmaedit.json").write_text(json.dumps({"source_media_id": source.id}))
        for media in (source, edit):
            await retain_chat_draft(s, media.id, chat.id)
        await s.commit()
        await finalize_due_chat_deletions(s, profile_id="default", now=datetime.utcnow(), grace_seconds=0)
        assert await owners(s, source.id) == {("legacy_editor_source", str(edit.id))}
    import delete_operations
    unlink = delete_operations._unlink_staged_manifests

    def fail_edit(**kwargs):
        if any(item.media_id == edit.id for item in kwargs["staged_items"]):
            raise PermissionError("injected unlink failure")
        return unlink(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(delete_operations, "_unlink_staged_manifests", fail_edit)
        await drain_deletions()
    async with generation_db_session() as s:
        assert await s.get(MediaItem, edit.id) is None
        item = await s.scalar(select(DeleteOperationItem).where(DeleteOperationItem.media_id == edit.id))
        assert item.state == "unlink_failed"
        assert Path(f"{edit.file_path}.stimmaedit.json").exists()
        await collect_settled_inputs(s, startup=True)
        assert await owners(s, source.id) == {("legacy_editor_source", str(edit.id))}
        assert (await s.get(MediaItem, source.id)).deletion_pending_at is None
        await delete_operations.retry_delete_operation(s, item.operation_id)
    await drain_deletions()
    async with generation_db_session() as s:
        assert await s.get(MediaItem, edit.id) is None
        await collect_settled_inputs(s, startup=True)
        await collect_settled_inputs(s)
        await s.commit()
        assert (await s.get(MediaItem, source.id)).deletion_pending_at
    await drain_deletions()
    async with generation_db_session() as s:
        assert await s.get(MediaItem, source.id) is None
