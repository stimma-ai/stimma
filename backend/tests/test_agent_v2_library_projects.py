"""The library tool's project action: organize work into a project from chat."""

import json
from pathlib import Path

from sqlalchemy import select

from asset_service import create_asset_from_media
from database import Chat, Collection, CollectionSection, Project, ProjectAsset
from tests.helpers.media import create_media_item
from agent.v2 import service
from agent.v2.tools.library import library
from agent.v2.workspace import get_workspace_dir


def _capture_broadcasts(monkeypatch):
    events = []

    async def capture(event, payload, *args, **kwargs):
        events.append((event, payload))

    monkeypatch.setattr("utils.websocket.ws_manager.broadcast", capture)
    return events


class _Ws:
    def __init__(self):
        self.events = []

    async def broadcast(self, event, payload, *args, **kwargs):
        self.events.append((event, payload))


async def test_project_create_add_assets_and_collection(db_session, monkeypatch):
    events = _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        loose = await create_media_item(session, file_path=Path("/library/proj-loose.png"))
        in_collection = await create_media_item(session, file_path=Path("/library/proj-coll.png"))
        await create_asset_from_media(session, media_id=loose.id)
        collected = await create_asset_from_media(session, media_id=in_collection.id)
        await library(
            action="collection", media_id=in_collection.id,
            collection_name="Proj Picks", operation="add", session=session,
        )

        created = json.loads(await library(
            action="project", operation="create", project_name="Brand refresh", session=session,
        ))
        project_id = created["project"]["project_id"]
        assert created["project"]["name"] == "Brand refresh"
        assert any(e == "project_created" and p["project"]["id"] == project_id for e, p in events)

        added = json.loads(await library(
            action="project", operation="add", target_project_id=project_id,
            media_ids=[loose.id], collection_name="Proj Picks", session=session,
        ))
        assert added["added_assets"] == 2
        assert added["collection"]["name"] == "Proj Picks"

        members = set(await session.scalars(
            select(ProjectAsset.asset_id).where(
                ProjectAsset.project_id == project_id, ProjectAsset.deleted_at.is_(None),
            )
        ))
        assert collected.id in members and len(members) == 2
        collection = await session.scalar(select(Collection).where(Collection.name == "Proj Picks"))
        assert collection.project_id == project_id
        assert any(e == "collection_updated" and p["collection"]["id"] == collection.id for e, p in events)
        changed = [p for e, p in events if e == "project_assets_changed" and p["project_id"] == project_id]
        assert changed and changed[-1]["action"] == "added"

        listed = json.loads(await library(action="project", operation="list", session=session))
        assert {"project_id": project_id, "name": "Brand refresh"} in listed["projects"]

        renamed = json.loads(await library(
            action="project", operation="rename", target_project_id=project_id,
            project_name="Brand refresh 2026", session=session,
        ))
        assert renamed["project"]["name"] == "Brand refresh 2026"

        removed = json.loads(await library(
            action="project", operation="remove", target_project_id=project_id,
            media_id=loose.id, session=session,
        ))
        assert removed["removed"] == 1


async def test_project_errors_are_plain(db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        assert "Unknown operation" in await library(action="project", operation="explode", session=session)
        assert "Say which project" in await library(action="project", operation="add", session=session)
        assert "not found" in await library(
            action="project", operation="add", target_project_id=999999, media_id=1, session=session,
        )
        project = Project(name="Empty target")
        session.add(project)
        await session.commit()
        assert "say what goes in the project" in await library(
            action="project", operation="add", target_project_id=project.id, session=session,
        )


async def test_move_chat_waits_for_the_turn_to_end(db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        chat = Chat(name="Organize me")
        session.add(chat)
        project = Project(name="Moving in")
        session.add(project)
        await session.commit()
        chat_id, project_id = chat.id, project.id

        workspace = get_workspace_dir(chat_id, None)
        (workspace / "notes.md").write_text("keep me")

        key = service._chat_key(chat_id)
        service._active_chat_executions.add(key)
        try:
            result = json.loads(await library(
                action="project", operation="move_chat", target_project_id=project_id,
                chat_id=chat_id, project_id=None, session=session,
            ))
            assert result["chat_moved"] == "when_turn_ends"
            # Mid-turn nothing moves: the running agent still uses this workspace.
            await session.refresh(chat)
            assert chat.project_id is None
            assert (workspace / "notes.md").exists()
            listed = json.loads(await library(
                action="project", operation="list", chat_id=chat_id, session=session,
            ))
            assert listed["this_chat_moving_to_project_id"] == project_id
        finally:
            ws = _Ws()
            await service._finish_execution(chat_id, ws)

    assert not service.is_execution_active(chat_id)
    async with db_session() as session:
        moved = await session.get(Chat, chat_id)
        assert moved.project_id == project_id
    new_workspace = get_workspace_dir(chat_id, project_id)
    assert (new_workspace / "notes.md").read_text() == "keep me"
    assert not (workspace / "notes.md").exists()
    updates = [p for e, p in ws.events if e == "chat_updated"]
    assert updates and updates[0]["project_id"] == project_id
    assert service.pending_chat_move(chat_id) is None


async def test_move_chat_waits_out_a_permission_or_question_pause(db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        chat = Chat(name="Asks first", generation_settings=json.dumps({"_v2_ask_pending": {"turn": 2}}))
        project = Project(name="Later")
        session.add_all([chat, project])
        await session.commit()
        chat_id, project_id = chat.id, project.id

    service.request_chat_move(chat_id, project_id)
    # Paused for the user's answer: the resumed turn still runs its planned calls here.
    await service._finish_execution(chat_id, _Ws())
    async with db_session() as session:
        assert (await session.get(Chat, chat_id)).project_id is None
    assert service.pending_chat_move(chat_id) == project_id

    # The resumed turn clears its pause and ends for real: now it moves.
    async with db_session() as session:
        paused = await session.get(Chat, chat_id)
        paused.generation_settings = "{}"
        await session.commit()
    await service._finish_execution(chat_id, _Ws())
    async with db_session() as session:
        assert (await session.get(Chat, chat_id)).project_id == project_id
    assert service.pending_chat_move(chat_id) is None


async def test_a_new_message_ending_the_pause_moves_the_chat_first(db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        chat = Chat(name="Asked, then moved on", generation_settings=json.dumps({"_v2_ask_pending": {"turn": 1}}))
        project = Project(name="Destination")
        session.add_all([chat, project])
        await session.commit()
        chat_id, project_id = chat.id, project.id

    service.request_chat_move(chat_id, project_id)
    async with db_session() as session:
        chat = await session.get(Chat, chat_id)
        await service.interrupt_execution(chat, session, _Ws())
        # The caller's own copy already reads the new project.
        assert chat.project_id == project_id
    assert service.pending_chat_move(chat_id) is None


async def test_move_chat_refuses_flow_chats_and_background_work(db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        chat = Chat(name="Busy")
        project = Project(name="Busy target")
        session.add_all([chat, project])
        await session.commit()

        class _Run:
            id = "bg-1"

        monkeypatch.setattr(
            "agent.v2.background.list_runs", lambda chat_id, include_finished=True: [_Run()]
        )
        result = await library(
            action="project", operation="move_chat", target_project_id=project.id,
            chat_id=chat.id, session=session,
        )
        assert "background work" in result and "bg-1" in result
        assert service.pending_chat_move(chat.id) is None


async def test_move_chat_into_current_project_is_a_no_op(db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    async with db_session() as session:
        project = Project(name="Already here")
        session.add(project)
        await session.flush()
        chat = Chat(name="Settled", project_id=project.id)
        session.add(chat)
        await session.commit()
        result = json.loads(await library(
            action="project", operation="move_chat", target_project_id=project.id,
            chat_id=chat.id, project_id=project.id, session=session,
        ))
        assert result["chat_moved"] is False
        assert service.pending_chat_move(chat.id) is None


async def test_library_schema_offers_projects():
    from agent.v2.tools_registry import get_tool

    tool = get_tool("library")
    names = {p.name for p in tool.parameters}
    assert {"project_name", "target_project_id"} <= names
    assert "project_id" not in names  # the chat's own project is context, not a parameter
    action = next(p for p in tool.parameters if p.name == "action")
    assert "project" in action.description
