"""Persistent agents use actual profile databases, queue rows, routes and tools."""
import asyncio
import json

import pytest
from sqlalchemy import select, update

from agent.v2.tools import orchestration as tools
from agent_runtime import chat_tasks as tasks, chats
from agent_runtime.actor import ChatActor
from database import Chat, ChatItem, ChatTask, Project, RuntimeInput, RuntimePause


@pytest.fixture
def signals(monkeypatch):
    seen = []
    monkeypatch.setattr(ChatActor, "signal", lambda self: seen.append(self.chat_id))
    return seen


async def make(session, **fields):
    chat = Chat(name=fields.pop("name", "Studio"), **fields)
    session.add(chat)
    await session.commit()
    return chat


async def delegate(session, parent, **kwargs):
    result = json.loads(await tools.delegate_task("Study the palette", title="Color", session=session,
                                                  chat_id=parent.id, **kwargs))
    return await session.get(Chat, result["child_chat_id"]), await session.get(ChatTask, result["task_id"])


async def finish(session, child, text):
    await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
    session.add(ChatItem(chat_id=child.id, item_type="assistant_message", message_text=text))
    await session.commit()
    await tasks._settle(session, child, await tasks.current(session, child.id))


async def notices(session, chat):
    return list(await session.scalars(select(RuntimeInput).where(
        RuntimeInput.chat_id == chat.id, RuntimeInput.input_uid.startswith("assignment-")
    ).order_by(RuntimeInput.id)))


async def test_fresh_chat_and_child_have_separate_lifetimes(db_session, client, signals, monkeypatch):
    from agent_runtime import chat_access
    from agent_runtime.routing import Route

    async def route(session, chat):
        return Route("pydantic_ai", "one", "small", "one:small", "high")

    async def catalog(chat):
        return [{"model": "two:large", "provider": "two", "efforts": ["medium"], "name": "Large"}]

    monkeypatch.setattr(chat_access, "chat_route", route)
    monkeypatch.setattr(chat_access, "catalog", catalog)
    async with db_session() as session:
        root = await make(session, agent_tool_config='{"v2_permissions":{"bash":"deny"}}')
        session.add(ChatItem(chat_id=root.id, item_type="user_message", message_text="Private history"))
        await session.commit()
        independent = json.loads(await tools.launch("Independent", session=session, chat_id=root.id))
        other = await session.get(Chat, independent["chat_id"])
        assert other.parent_chat_id is None and other.model_slug == "one:small" and other.reasoning_effort == "high"
        assert await tasks.current(session, other.id) is None
        with pytest.raises(ValueError, match="unavailable"):
            await delegate(session, root, model="unknown")
        with pytest.raises(ValueError, match="supported effort"):
            await delegate(session, root, model="two:large", effort="extra")
        child, assignment = await delegate(session, root, model="two:large", effort="medium")
        assert (child.parent_chat_id, child.model_slug, child.reasoning_effort) == (root.id, "two:large", "medium")
        assert child.agent_tool_config == root.agent_tool_config
        assert signals == [other.id, child.id]
        assert (await session.scalars(select(ChatItem.message_text).where(
            ChatItem.chat_id == child.id))).all() == ["Study the palette"]
        listing = (await client.get("/api/chats")).json()["items"]
        assert {root.id, other.id} <= {c["id"] for c in listing} and child.id not in {c["id"] for c in listing}
        assert (await client.get(f"/api/chats/{child.id}/agents")).json()["parent"]["id"] == root.id
        assert (await client.get(f"/api/chats/{root.id}/agents")).json()["agents"][0]["task_id"] == assignment.id
        await finish(session, child, "Try warm gold.")
        assert signals[-1] == root.id and (await notices(session, root))[0].state == "queued"
        status = json.loads(await tools.status(assignment.id, session=session, chat_id=root.id))
        assert status["summary"] == "Try warm gold." and status["status"] == "completed"
        assert (await notices(session, root))[0].state == "dropped"
        assert (await client.delete(f"/api/chats/{root.id}")).status_code == 200
        await session.refresh(child)
        assert child.parent_chat_id is None and not child.deleted_at


async def test_peer_follow_up_only_wakes_the_requester(db_session, signals):
    async with db_session() as session:
        root = await make(session)
        peer = await make(session)
        child, first = await delegate(session, root)
        await finish(session, child, "Gold.")
        signals.clear()
        sent = json.loads(await tools.send(child.id, "Try blue", session=session, chat_id=peer.id))
        assert sent["task_id"] != first.id
        await finish(session, child, "Blue.")
        assert signals == [child.id, peer.id]
        assert len(await notices(session, root)) == 1
        with pytest.raises(ValueError, match="No such"):
            await tools.status(sent["task_id"], session=session, chat_id=root.id)
        latest = json.loads(await tools.read(child.id, session=session, chat_id=peer.id, limit=1))
        assert latest["task"]["summary"] == "Blue." and latest["more"]
        earlier = json.loads(await tools.read(child.id, session=session, chat_id=peer.id,
                                              before_id=latest["before_id"], limit=1))
        assert earlier["items"][0]["from_chat_id"] == peer.id
        assert earlier["items"][0]["text"] == "Try blue"
        assert len(await notices(session, peer)) == 1
        assert json.loads(first.result)["summary"] == "Gold."


async def test_project_boundaries_and_permissions(db_session, signals):
    async with db_session() as session:
        project = Project(name="Landscape")
        session.add(project)
        await session.flush()
        outside = await make(session, project_id=project.id, name="Canyon")
        caller = await make(session)
        protected = await make(session, agent_tool_config='{"v2_permissions":{"bash":"allow"}}')
        controlled = await make(session, generation_settings='{"mcp_origin":"client"}')
        screen = await make(session, scope_kind="tool_screen")
        ids = [c["chat_id"] for c in json.loads(await tools.list_chats(session=session, chat_id=caller.id))["chats"]]
        assert protected.id in ids and not set(ids) & {screen.id, controlled.id, outside.id}
        with pytest.raises(ValueError, match="broader"):
            await tools.send(protected.id, "hello", session=session, chat_id=caller.id)
        for target in (outside, controlled, screen):
            with pytest.raises(ValueError, match="unavailable"):
                await tools.read(target.id, session=session, chat_id=caller.id)
        with pytest.raises(ValueError, match="ordinary"):
            await tools.list_chats(session=session, chat_id=controlled.id)
        await tools.send(caller.id, f"@chat:{outside.id}", session=session, chat_id=protected.id)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == caller.id).values(state="consumed"))
        await session.commit()
        with pytest.raises(ValueError, match="unavailable"):
            await tools.read(outside.id, session=session, chat_id=caller.id)
        item = ChatItem(chat_id=caller.id, item_type="user_message", message_text=f"Check @chat:{outside.id}.")
        session.add(item)
        await session.flush()
        chats.enqueue_user(session, caller, item)
        await session.flush()
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == caller.id).values(state="consumed"))
        await session.commit()
        assert json.loads(await tools.read(outside.id, session=session, chat_id=caller.id))["name"] == "Canyon"


async def test_nested_work_stop_and_late_delivery(db_session, signals):
    async with db_session() as session:
        parent = await make(session)
        child, first = await delegate(session, parent)
        grandchild, second = await delegate(session, child)
        await finish(session, child, "Still waiting.")
        assert first.status == "waiting_for_children" and not await notices(session, parent)
        assert await tasks.wait(child.id, 0.01)
        assert second.finished_at is None
        await chats.stop(parent.id, keep_generating=False)
        for task in (first, second):
            await session.refresh(task)
            assert task.status == "cancelled"
        await tasks._finish(session, grandchild, second, "completed", {"summary": "Too late."})
        assert not await notices(session, child) and not await notices(session, parent)
        assert (await tasks.cancel(second.id, child.id))["status"] == "cancelled"
        pending = list(await session.scalars(select(RuntimeInput).where(
            RuntimeInput.chat_id == grandchild.id, RuntimeInput.state != "dropped")))
        assert not pending


async def test_questions_wake_requester_once_and_do_not_approve(db_session, signals):
    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
        pause = RuntimePause(chat_id=child.id, kind="ask_user", tool_name="ask_user", tool_use_id="q",
                             args_json='{"question":"Which palette?"}', args_hash="h")
        session.add_all([pause, ChatItem(chat_id=child.id, item_type="hitl_request", item_metadata='{"tool_call_id":"q"}')])
        await session.commit()
        await tasks._settle(session, child, task)
        await tasks._settle(session, child, task)
        assert len(await notices(session, root)) == 1 and task.status == "waiting_for_user"
        assert json.loads(task.result)["answer_to"] == pause.id
        with pytest.raises(ValueError, match="Waiting"):
            await tools.send(child.id, "skip", session=session, chat_id=root.id, mode="restart")
        await tools.send(child.id, "Warm", session=session, chat_id=root.id, answer_to=pause.id)
        await session.refresh(pause)
        assert pause.state == "resolved" and signals[-1] == child.id
        permission = RuntimePause(chat_id=child.id, kind="permission", tool_name="bash", tool_use_id="p",
                                  args_json="{}", args_hash="h")
        session.add(permission)
        await session.commit()
        await tasks._settle(session, child, task)
        with pytest.raises(ValueError, match="grant permission"):
            await tools.send(child.id, "Yes", session=session, chat_id=root.id, answer_to=permission.id)
        assert permission.state == "open"
        await tasks.cancel(task.id, root.id)


async def test_crash_between_last_answer_and_notification_does_not_repeat_work(db_session, signals):
    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
        session.add(ChatItem(chat_id=child.id, item_type="assistant_message", message_text="Delivered."))
        await session.commit()
        signals.clear()
        for _ in range(2):
            await tasks.settle_at_startup(session)
        assert not signals
        assert task.status == "completed" and len(await notices(session, root)) == 1
        assert json.loads(task.result)["summary"] == "Delivered."


async def test_explicit_fork_and_merge_back(db_session, signals):
    async with db_session() as session:
        parent = await make(session)
        session.add(ChatItem(chat_id=parent.id, item_type="user_message", message_text="Shared prompt"))
        await session.commit()
        fork = json.loads(await tools.transfer("fork", session=session, chat_id=parent.id))
        assert not signals and not fork["running"]
        child = await session.get(Chat, fork["chat_id"])
        assert child.parent_chat_id is None and child.original_chatitem_id
        item = ChatItem(chat_id=child.id, item_type="user_message", message_text="New content")
        session.add(item)
        await session.flush()
        chats.enqueue_user(session, child, item)
        await session.commit()
        await tools.transfer("merge_back", session=session, chat_id=child.id)
        assert signals == [parent.id]
        last = await session.scalar(select(ChatItem).where(ChatItem.chat_id == parent.id)
                                    .order_by(ChatItem.id.desc()).limit(1))
        assert "New content" in last.message_text and "Shared prompt" not in last.message_text


async def test_attached_revisions_shared_project_and_only_final_outputs(db_session, signals, tmp_path):
    from agent.v2.workspace import get_project_workspace, get_workspace_dir
    from asset_service import create_asset_from_media
    from tests.helpers.media import create_media_item

    async with db_session() as session:
        project = Project(name="Print")
        session.add(project)
        await session.flush()
        root = await make(session, project_id=project.id)
        source = tmp_path / "sample.png"
        source.write_bytes(b"sample")
        image = await create_media_item(session, file_path=source)
        asset = await create_asset_from_media(session, media_id=image.id)
        other = await create_media_item(session)
        await session.commit()
        child, task = await delegate(session, root, asset_ids=[asset.id], media_ids=[image.id])
        first = await session.get(ChatItem, task.start_item_id)
        assert json.loads(first.media_ids) == [image.id]
        assert json.loads(first.item_metadata)["workspace_files"][0]["media_id"] == image.id
        assert (get_workspace_dir(child.id, child.project_id) / source.name).read_bytes() == b"sample"
        assert not (get_workspace_dir(root.id, root.project_id) / source.name).exists()
        assert get_project_workspace(root.project_id) == get_project_workspace(child.project_id)
        session.add_all([
            ChatItem(chat_id=child.id, item_type="media_display", show_role="intermediate", media_id=other.id),
            ChatItem(chat_id=child.id, item_type="media_display", show_role="final", media_id=image.id),
        ])
        await finish(session, child, "Ready.")
        assert json.loads(task.result) == {"summary": "Ready.", "media_ids": [image.id], "asset_ids": [asset.id]}
        image.file_unavailable = True
        await session.commit()
        with pytest.raises(ValueError, match="unavailable"):
            await delegate(session, root, asset_ids=[asset.id])


async def test_moving_chats_stays_within_the_project_boundary(db_session, signals, client):
    async with db_session() as session:
        project = Project(name="Posters")
        session.add(project)
        root = await make(session)
        child, task = await delegate(session, root)
        for chat in (root, child):
            assert (await client.patch(f"/api/chats/{chat.id}", json={"project_id": project.id})).status_code == 409
        assert (await client.post(f"/api/chats/{child.id}/agents/{task.id}/stop")).status_code == 404
        assert (await client.post(f"/api/chats/{root.id}/agents/{task.id}/stop")).json()["status"] == "cancelled"
        moved = await client.patch(f"/api/chats/{child.id}", json={"project_id": project.id})
        assert moved.status_code == 200 and moved.json()["parent_chat_id"] is None
        assert (await client.get(f"/api/chats/{root.id}/agents")).json()["agents"] == []
        await session.refresh(child)
        with pytest.raises(ValueError, match="unavailable"):
            await tools.read(child.id, session=session, chat_id=root.id)


async def test_stale_cancel_does_not_interrupt_the_next_assignment(db_session, signals):
    async with db_session() as session:
        root = await make(session)
        child, prior = await delegate(session, root)
        await finish(session, child, "First result.")
        sent = json.loads(await tools.send(child.id, "One more", session=session, chat_id=root.id))
        actor = chats.actor(child.id)
        assert not await actor.stop(keep_generating=False, assignment_id=prior.id)
        assert not actor.stopped
        assert (await tasks.current(session, child.id)).id == sent["task_id"]
        assert (await tasks.cancel(prior.id, root.id))["status"] == "completed"


async def test_changed_explicit_target_does_not_fall_back(db_session, signals):
    from agent_runtime.routing import Route

    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        task.requested_model = child.model_slug = "one:chosen"
        await session.commit()
        assert not await tasks.started(session, child, Route("pydantic_ai", "two", "other", "two:other", None))


async def test_page_long_items_and_read_activity(db_session, signals):
    async with db_session() as session:
        caller, other = await make(session), await make(session)
        long_text = "a" * 20000 + "last"
        item = ChatItem(chat_id=other.id, item_type="assistant_message", message_text=long_text)
        session.add_all([item, ChatItem(chat_id=other.id, item_type="tool_call", tool_name="show", tool_args="{}")])
        await session.commit()
        args = {"session": session, "chat_id": caller.id}
        page = json.loads(await tools.read(other.id, **args))["items"]
        assert len(page) == 1 and page[0]["next_text_offset"] == 4000
        part = json.loads(await tools.read(other.id, **args, item_id=item.id, text_offset=4000))["items"][0]
        assert part["next_text_offset"] == 20000
        last = json.loads(await tools.read(other.id, **args, item_id=item.id, text_offset=20000))["items"][0]
        assert last["text"] == "last" and "next_text_offset" not in last
        assert page[0]["text"] + part["text"] + last["text"] == long_text
        activity = json.loads(await tools.read(other.id, **args, after_id=item.id, view="activity"))
        assert activity["items"][0]["tool"] == "show"
        assert not json.loads(await tools.wait(other.id, **args))["timed_out"]


async def test_cancel_from_waiting_agents_panel_wakes_only_that_agent(db_session, client, signals):
    async with db_session() as session:
        parent = await make(session)
        child, first = await delegate(session, parent)
        _, second = await delegate(session, child)
        await finish(session, child, "Waiting.")
        signals.clear()
        assert (await client.post(f"/api/chats/{child.id}/agents/{second.id}/stop")).json()["status"] == "cancelled"
        assert signals == [child.id]
        assert first.status == "waiting_for_children"
        assert (await notices(session, child))[0].state == "queued"
        await finish(session, child, "The other agent stopped.")
        assert first.status == "completed" and signals == [child.id, parent.id]


@pytest.mark.parametrize("action", ["delete", "range", "clear", "decline"])
async def test_removing_an_open_request_ends_its_assignment(db_session, client, signals, action):
    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        leaf, subtask = await delegate(session, child)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
        pause = RuntimePause(chat_id=child.id, kind="permission", tool_name="bash", tool_use_id="q",
                             args_json='{"command":"uname -s"}', args_hash="h")
        card = ChatItem(chat_id=child.id, item_type="hitl_request", item_metadata='{"tool_call_id":"q"}')
        session.add_all([pause, card])
        await session.commit()
        await tasks._settle(session, child, task)
        assert task.status == "waiting_for_user"
        if action == "delete":
            response = await client.delete(f"/api/chats/items/{card.id}")
        elif action == "range":
            response = await client.post(f"/api/chats/{child.id}/items/{card.id}/delete-from-here")
        elif action == "decline":
            response = await client.post(f"/api/chats/{child.id}/human-response",
                                         json={"request_item_id": card.id, "approved": False, "scope": "once"})
        else:
            response = await client.post(f"/api/chats/{child.id}/clear")
        assert response.status_code == 200
        await session.refresh(task)
        assert task.status == "cancelled"
        await session.refresh(subtask)
        assert subtask.status == "cancelled" and chats.actor(leaf.id).stopped
        assert not await notices(session, child)
        assert [r.state for r in await notices(session, root)] == ["dropped", "queued"]


async def test_recovery_does_not_report_progress_as_a_final_result(db_session, signals):
    from agent_runtime import errors

    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
        session.add(ChatItem(chat_id=child.id, item_type="assistant_message", message_text="Starting work."))
        errors.add(session, child.id, errors.restart_interrupted())
        await session.commit()
        await tasks.settle_at_startup(session)
        assert task.status == "failed" and "restart" in json.loads(task.result)["summary"]


@pytest.mark.parametrize("action", ["stop", "decline", "delete", "range", "approve", "decline_paused", "delete_paused"])
async def test_permission_inside_code_wakes_requester_and_closes_on_stop(db_session, client, signals, monkeypatch, action):
    from agent.v2 import tool_permission_gate as gate

    async def ask(*args):
        return "ask"

    monkeypatch.setattr(gate, "_configured_decision", ask)
    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        _, nested = await delegate(session, child)
        paused = action.endswith("_paused")
        if paused:
            action = action.removesuffix("_paused")
            pause = RuntimePause(chat_id=child.id, kind="ask_user", tool_name="ask_user", tool_use_id="q",
                                 args_json='{"question":"Which?"}', args_hash="h")
            question = ChatItem(chat_id=child.id, item_type="hitl_request", item_metadata='{"tool_call_id":"q"}')
            session.add_all([pause, question])
            await session.commit()
            await tasks._settle(session, child, task)
            shown = asyncio.Queue()
            notify = gate._notify_requester

            async def capture(maker, chat_id, card_id=None):
                await notify(maker, chat_id, card_id)
                if card_id:
                    shown.put_nowait(card_id)

            monkeypatch.setattr(gate, "_notify_requester", capture)
        pending = asyncio.create_task(gate.ensure_tool_permission(
            chat_id=child.id, tool_id="test.tool", kwargs={}, run_cache={}, session_maker=db_session))
        try:
            if paused:
                card = await asyncio.wait_for(shown.get(), 3)
                await session.refresh(task)
                assert task.pause_id == pause.id
            else:
                assert not await tasks.wait(child.id, 3)
                await session.refresh(task)
                assert json.loads(task.result)["needs_approval"]
                card = json.loads(task.result)["approval_card_id"]
            assert task.status == "waiting_for_user" and gate.waiting_for_permission(child.id)
            if action == "stop":
                assert (await tasks.cancel(task.id, root.id))["status"] == "cancelled"
            elif action == "delete":
                assert (await client.delete(f"/api/chats/items/{card}")).status_code == 200
            elif action == "range":
                assert (await client.post(f"/api/chats/{child.id}/items/{card}/delete-from-here")).status_code == 200
            else:
                response = await client.post(f"/api/chats/{child.id}/human-response", json={
                    "request_item_id": card, "approved": action == "approve", "scope": "once"})
                assert response.status_code == 200
            if action == "approve":
                await asyncio.wait_for(pending, 2)
                await session.refresh(task)
                await session.refresh(nested)
                assert task.status == nested.status == "working"
                return
            assert not gate.waiting_for_permission(child.id)
            with pytest.raises(asyncio.CancelledError):
                await pending
            await session.refresh(task)
            await session.refresh(nested)
            assert task.status == nested.status == "cancelled"
            if paused:
                await session.refresh(pause)
                assert pause.state != "open"
                answers = await session.scalars(select(ChatItem.item_metadata).where(
                    ChatItem.chat_id == child.id, ChatItem.item_type == "hitl_response"))
                assert any(json.loads(a).get("request_item_id") == question.id for a in answers)
            expected = ["dropped"] if action == "stop" else ["dropped", "queued"]
            assert [r.state for r in await notices(session, root)] == expected
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_cancel_during_wait_transition_does_not_strand_parent(db_session, signals, monkeypatch):
    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        _, nested = await delegate(session, child)
        transition = tasks._transition

        async def race(db, row, **values):
            if row.id == task.id and values.get("status") == "waiting_for_children":
                assert (await tasks.cancel(nested.id, child.id))["status"] == "cancelled"
            return await transition(db, row, **values)

        monkeypatch.setattr(tasks, "_transition", race)
        await finish(session, child, "Working on it.")
        await session.refresh(nested)
        assert nested.status == "cancelled"
        assert task.finished_at or any(r.state == "queued" for r in await notices(session, child))


async def test_retry_of_failed_revision_keeps_requester(db_session, client, signals, monkeypatch):
    async with db_session() as session:
        root, peer = await make(session), await make(session)
        child, _ = await delegate(session, root)
        await finish(session, child, "First.")
        await tools.send(child.id, "Revise", session=session, chat_id=peer.id)
        previous = await tasks.current(session, child.id)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
        session.add(ChatItem(chat_id=child.id, item_type="error", message_text="Interrupted"))
        await tasks._settle(session, child, previous, error="Interrupted")
        called = asyncio.Event()
        monkeypatch.setattr(ChatActor, "signal", lambda self: called.set())
        assert (await client.post(f"/api/chats/{child.id}/retry")).status_code == 200
        await asyncio.wait_for(called.wait(), 2)
        retry = await tasks.current(session, child.id)
        assert retry and retry.requester_id == peer.id and retry.id != previous.id
        await finish(session, child, "Revised.")
        assert len(await notices(session, peer)) == 2 and len(await notices(session, root)) == 1
        assert previous.status == "failed" and json.loads(retry.result)["summary"] == "Revised."


@pytest.mark.parametrize(("count", "permission"), [
    (1, None), (2, None), (1, "during_turn"), (1, "after_turn"), (1, "turn_ends_during_cleanup"),
    (1, "decline"), (1, "stop_chat"),
])
async def test_stop_last_background_run_settles_assignment(db_session, client, signals, monkeypatch, count, permission):
    from agent.v2 import background, service, tool_permission_gate as gate

    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        finished = asyncio.Queue()
        generate = asyncio.Event()

        async def ask(*args):
            return "ask"

        monkeypatch.setattr(gate, "_configured_decision", ask)

        async def work():
            await generate.wait()
            await gate.ensure_tool_permission(chat_id=child.id, tool_id="test.tool", kwargs={},
                                              run_cache={}, session_maker=db_session)

        async def receipt(run, output):
            await service._on_background_finished(run, output)
            finished.put_nowait(run.id)

        runs = [background.detach(
            child.id, background.ForegroundRun(control=background.RunControl(session_maker=db_session), label="Generating"),
            asyncio.create_task(work()), reason="long", wake=True, on_finished=receipt,
        ) for _ in range(count)]
        try:
            if permission not in ("during_turn", "turn_ends_during_cleanup"):
                await finish(session, child, "Generating.")
            if permission:
                generate.set()
                assert not await tasks.wait(child.id, 3)
            if permission == "during_turn":
                await session.refresh(task)
                await finish(session, child, "Generating.")
            if permission == "turn_ends_during_cleanup":
                # The gate saw a running turn, but its write lands after that
                # turn has already committed its wait for the detached job.
                monkeypatch.setattr(chats, "is_running", lambda chat_id: True)
                transition = tasks._transition

                async def end_turn(db, row, *conditions, **values):
                    if row.id == task.id and values.get("status") == "working":
                        await finish(session, child, "Generating.")
                    return await transition(db, row, *conditions, **values)

                monkeypatch.setattr(tasks, "_transition", end_turn)
            signals.clear()
            for run in runs:
                await session.refresh(task)
                assert task.status == ("waiting_for_user" if permission else "waiting_for_children") and not signals
                if permission == "decline":
                    card = json.loads(task.result)["approval_card_id"]
                    response = await client.post(f"/api/chats/{child.id}/human-response", json={
                        "request_item_id": card, "approved": False, "scope": "once"})
                elif permission == "stop_chat":
                    response = await client.post(f"/api/chats/{child.id}/stop")
                else:
                    response = await client.post(f"/api/chats/{child.id}/background/{run.id}/cancel")
                    run.task.cancel()  # The code worker observes stop_requested.
                assert response.status_code == 200
                assert run.control.stop_requested and not run.wake
                assert await asyncio.wait_for(finished.get(), 3) == run.id
        finally:
            for run in runs:
                run.task.cancel()
        await session.refresh(task)
        assert task.status == "cancelled" and signals == [root.id]
        assert [r.state for r in await notices(session, root)] == (["dropped", "queued"] if permission else ["queued"])
        assert not await tasks.inputs.queued(session, child.id)


@pytest.mark.parametrize("ended", [False, True])
async def test_stopped_receipts_never_resume_a_busy_or_ended_child(db_session, signals, ended):
    async with db_session() as session:
        root = await make(session)
        child, task = await delegate(session, root)
        await session.execute(update(RuntimeInput).where(RuntimeInput.chat_id == child.id).values(state="consumed"))
        await session.commit()
        if ended:
            await tasks.cancel(task.id, root.id)
        signals.clear()
        note = {"text": "Stopped.", "task": {"id": "bg-1", "state": "failed", "stopped": True}}
        await chats.deliver_notification(child.id, note, None, wake=False)
        await session.refresh(task)
        assert task.status == ("cancelled" if ended else "working")
        assert not signals and child.id not in await tasks.inputs.chats_with_queued(session)
