import json

import pytest
from sqlalchemy import select

import app_dirs
from agent.v2.conversation import _items_to_messages
from agent.v2.workspace import get_workspace_dir, get_legacy_chat_workspace_dir
from utils.workspace_copy import workspace_digest
from agent_runtime import inputs
from agent_runtime.actor import ChatActor
from core.profile_context import get_current_profile
from database import Chat, ChatItem, DatabaseMeta, RuntimeInput
from privacy_upgrade_sweep import (
    PRIVACY_SWEEP_META_KEY,
    run_privacy_upgrade_sweep_for_profile,
)
from tests.test_trash import create_trashable_media, wait_for_delete_operation


async def permanently_delete(client, mid):
    assert (await client.delete(f"/api/media/{mid}")).is_success
    response = await client.delete(f"/api/trash/{mid}")
    result = await wait_for_delete_operation(client, response.json()["operation"]["id"])
    assert result["status"] == "completed"


@pytest.mark.parametrize(
    "copy", ["original", "edited", "shared", "symlink", "alias", "both_edited"]
)
async def test_delete_chat_attachments(copy, client, db_session, tmp_path):
    async with db_session() as session:
        chat = Chat(name="Attachments")
        session.add(chat)
        await session.flush()
        source = tmp_path / "first.png"
        source.write_bytes(b"original")
        first = await create_trashable_media(
            session, file_path=source, file_hash=workspace_digest(source)
        )
        second = await create_trashable_media(session)
        cid, mid, sibling = chat.id, first.id, second.id
        workspace = get_workspace_dir(cid)
        dest = workspace / source.name
        if copy == "symlink":
            outside = tmp_path / "outside"
            outside.write_bytes(b"original")
            dest.symlink_to(outside)
        else:
            dest.write_bytes(b"edited" if copy == "edited" else b"original")
        if copy == "both_edited":
            source.write_bytes(b"edited")
            dest.write_bytes(b"edited")
        files = [
            {"media_id": mid, "filename": source.name},
            {"media_id": sibling, "filename": "second.png", "source_media_ids": [mid]},
        ]
        meta = {"workspace_files": files, "attachments": files}
        if copy == "alias":
            (workspace / "alias.png").symlink_to(dest)
            meta["workspace_refs"] = [{"root": "chat", "path": "alias.png"}]
        if copy == "shared":
            meta["workspace_refs"] = [{"root": "chat", "path": source.name}]
        item = ChatItem(
            chat_id=cid,
            item_type="user_message",
            message_text="keep this",
            item_metadata=json.dumps(meta),
            media_ids=json.dumps([mid, sibling]),
        )
        session.add(item)
        session.add(
            inputs.new(
                cid,
                "followup",
                "next",
                {
                    "message_text": "next",
                    "selected_media_ids": [mid, sibling],
                    "item_metadata": {"attachments": files},
                },
            )
        )
        steer = inputs.new(
            cid,
            "steer",
            "steer",
            {
                "message_text": "continue",
                "selected_media_ids": [mid, sibling],
                "workspace_files": files,
                "attachments": files,
            },
        )
        steer.state = "held"
        session.add(steer)
        await session.commit()
        item_id = item.id

    await permanently_delete(client, mid)
    assert dest.exists() == (copy != "original")
    if copy in ("edited", "both_edited"):
        assert dest.read_bytes() == b"edited"
    if copy == "symlink":
        assert outside.read_bytes() == b"original"
    held, queued = (await client.get(f"/api/chats/{cid}/queue")).json()["items"]
    assert held["held"]
    for pending in (held, queued):
        assert pending["selected_media_ids"] == [sibling]
        assert pending["attachments"] == [
            {"media_id": sibling, "filename": "second.png", "source_media_ids": []}
        ]
    async with db_session() as session:
        rows = await inputs.held(session, cid)
        rendered = await ChatActor(get_current_profile(), cid)._render(session, rows)
        assert (
            "continue" in rendered
            and "second.png" in rendered
            and source.name not in rendered
        )
        item = await session.get(ChatItem, item_id)
        text = _items_to_messages([item], "system")[-1]["content"]
        assert "keep this" in text and "second.png" in text
        assert f"media_id={mid}" not in text

    await permanently_delete(client, sibling)
    async with db_session() as session:
        item = await session.get(ChatItem, item_id)
        text = _items_to_messages([item], "system")[-1]["content"]
        assert "keep this" in text and "Attached files in workspace" not in text


@pytest.mark.parametrize("cached", [False, True])
async def test_already_swept_profile_reconciles_legacy_steer(
    client, db_session, cached
):
    profile = get_current_profile()
    async with db_session() as session:
        chat = Chat(name="Old queue")
        session.add(chat)
        await session.flush()
        cid = chat.id
        workspace = (
            get_legacy_chat_workspace_dir(cid) if cached else get_workspace_dir(cid)
        )
        workspace.mkdir(parents=True, exist_ok=True)
        dest = workspace / "orphan.png"
        dest.write_bytes(b"possibly edited")
        row = inputs.new(
            cid,
            "steer",
            "held",
            {
                "message_text": "keep this",
                "selected_media_ids": [999999],
                "workspace_files": [{"media_id": 999999, "filename": dest.name}],
            },
        )
        row.state = "held"
        session.add(row)
        await session.merge(DatabaseMeta(key=PRIVACY_SWEEP_META_KEY, value="1"))
        marker = await session.get(DatabaseMeta, "chat_attachment_cleanup_v1")
        if marker:
            await session.delete(marker)
        await session.commit()

    await run_privacy_upgrade_sweep_for_profile(profile)
    async with db_session() as session:
        row = await session.scalar(
            select(RuntimeInput).where(RuntimeInput.chat_id == cid)
        )
        assert inputs.payload(row) == {
            "message_text": "keep this",
            "selected_media_ids": [],
            "workspace_files": [],
        }
    assert not dest.exists()
    assert not (get_workspace_dir(cid) / dest.name).exists()
    recovered = list(
        app_dirs.get_profile_dir(profile_id=profile).glob(
            "recovered-attachment-*/orphan.png"
        )
    )
    assert recovered and all(p.read_bytes() == b"possibly edited" for p in recovered)
