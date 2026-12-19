"""``/api/productions``: live timeline, program, text pictures, drafts and "Save version"."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from database import Asset, AssetRevision, Chat, ChatItem, MediaItem, MediaLineage, MediaOwner, UserPreference
from productions import bundle as B
from productions.tests.app_support import (  # noqa: F401  (fixtures)
    FAILING_PROGRAM,
    PROGRAM,
    client,
    db_session,
    delete_worker_test_lifetime,
    event_loop,
    fake_render,
    fresh_plan_pacing,
    make_video,
    productions_routes,
    temp_appdata_dir,
    test_app,
)


def _items(timeline):
    return {it["id"]: it for track in timeline["tracks"] for it in track["items"]}


@pytest.mark.asyncio
async def test_timeline_merges_draft_over_saved_edits(client, db_session, tmp_path, productions_routes):
    async with db_session() as session:
        media_id, _, _, _ = await make_video(session, tmp_path, name="live", edits={"params": {"pace": 2.0}})

    plain = await client.post(f"/api/productions/media/{media_id}/timeline", json={})
    assert plain.status_code == 200, plain.text
    body = plain.json()
    assert body["ok"] is True
    assert _items(body["timeline"])["intro"]["duration"] == pytest.approx(1.0)  # saved pace 2.0

    drafted = await client.post(f"/api/productions/media/{media_id}/timeline",
                                json={"edits": {"params": {"pace": 1.0}, "overrides": {"b": {"out_delta": -0.5}}}})
    timeline = drafted.json()["timeline"]
    items = _items(timeline)
    assert items["intro"]["duration"] == pytest.approx(0.5)
    assert items["b"]["src_out"] == pytest.approx(0.5)
    assert "out_delta" in str(items["b"]["edited"])

    # No body at all is the saved state.
    bare = await client.post(f"/api/productions/media/{media_id}/timeline")
    assert _items(bare.json()["timeline"])["intro"]["duration"] == pytest.approx(1.0)

    # Text pictures are rendered by the server and served by key.
    key = items["title"]["image"]["key"]
    png = await client.get(f"/api/productions/text/{key}.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert (await client.get("/api/productions/text/../../secret.png")).status_code == 404
    assert (await client.get("/api/productions/text/NOTHEX.png")).status_code == 404
    assert (await client.get(f"/api/productions/text/{'0' * 32}.png")).status_code == 404


@pytest.mark.asyncio
async def test_program_errors_come_back_as_ok_false_with_the_line(client, db_session, tmp_path, productions_routes):
    async with db_session() as session:
        media_id, _, _, _ = await make_video(session, tmp_path, name="failing", program=FAILING_PROGRAM)
    resp = await client.post(f"/api/productions/media/{media_id}/timeline", json={"edits": {"params": {"boom": True}}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "boom" in body["error"]
    assert body["line"] == 4

    program = await client.get(f"/api/productions/media/{media_id}/program")
    assert program.json() == {"filename": "video.py", "source": FAILING_PROGRAM}


@pytest.mark.asyncio
async def test_unknown_media_and_plain_videos(client, db_session, tmp_path, productions_routes):
    from productions.tests.app_support import clip_media

    async with db_session() as session:
        plain = await clip_media(session, tmp_path, "plain")
        await session.commit()
    assert (await client.post("/api/productions/media/999999/timeline", json={})).status_code == 404
    assert (await client.post(f"/api/productions/media/{plain.id}/timeline", json={})).status_code == 400


@pytest.mark.asyncio
async def test_draft_get_put_delete(client, productions_routes):
    assert (await client.get("/api/productions/assets/4242/draft")).json() == {"asset_id": 4242, "edits": None}
    put = await client.put("/api/productions/assets/4242/draft",
                           json={"edits": {"params": {"pace": 1.2}, "takes": {"b": "t2"}, "junk": 1}})
    assert put.status_code == 200
    expected = {"overrides": {}, "takes": {"b": "t2"}, "params": {"pace": 1.2}}
    assert put.json()["edits"] == expected
    assert (await client.get("/api/productions/assets/4242/draft")).json()["edits"] == expected
    assert (await client.delete("/api/productions/assets/4242/draft")).json()["deleted"] is True
    assert (await client.get("/api/productions/assets/4242/draft")).json()["edits"] is None
    assert (await client.delete("/api/productions/assets/4242/draft")).json()["deleted"] is False


@pytest.mark.asyncio
async def test_save_version_commits_next_revision_with_edits_and_clears_draft(
    client, db_session, tmp_path, productions_routes, fake_render, monkeypatch,
):
    from utils.websocket import ws_manager

    events = []

    async def capture(event, data=None, *args, **kwargs):
        events.append((event, data))

    monkeypatch.setattr(ws_manager, "broadcast", capture)

    async with db_session() as session:
        media_id, asset_id, slots, _ = await make_video(session, tmp_path, name="save", edits={"params": {"pace": 2.0}})
        chat = Chat(name="Video chat")
        session.add(chat)
        await session.commit()
        chat_id = chat.id
    await client.put(f"/api/productions/assets/{asset_id}/draft", json={"edits": {"overrides": {"b": {"out_delta": -0.5}}}})

    resp = await client.post(f"/api/productions/media/{media_id}/revision", json={
        "edits": {"overrides": {"b": {"out_delta": -0.5}}, "params": {"pace": 1.5}},
        "note": "Shorter second shot",
        "chat_id": chat_id,
    })
    assert resp.status_code == 200, resp.text
    v2 = resp.json()
    assert v2["asset_id"] == asset_id and v2["revision_number"] == 2 and v2["media_id"] != media_id
    assert ("asset_current_revision_changed",
            {"asset_id": asset_id, "revision_id": v2["revision_id"], "media_id": v2["media_id"]}) in events
    assert any(e == "chat_item_created" for e, _ in events)

    async with db_session() as session:
        asset = await session.get(Asset, asset_id)
        assert asset.current_revision_id == v2["revision_id"]
        revision = await session.get(AssetRevision, v2["revision_id"])
        assert revision.note == "Shorter second shot"
        stored = await B.load_production_source(session, v2["media_id"], "default")
        assert stored["edits"] == {"overrides": {"b": {"out_delta": -0.5}}, "takes": {}, "params": {"pace": 1.5}}
        assert stored["slots"] == slots and stored["program_source"] == PROGRAM
        assert await session.get(UserPreference, B.draft_key(asset_id)) is None

        new_media = await session.get(MediaItem, v2["media_id"])
        assert new_media.tool_id == B.TOOL_ID and new_media.file_format == "mp4"
        lineage = set(await session.scalars(select(MediaLineage.source_media_id).where(
            MediaLineage.media_id == v2["media_id"])))
        assert set(B.take_media_ids(slots)) | {media_id} <= lineage
        pins = set(await session.scalars(select(MediaOwner.media_id).where(
            MediaOwner.root_id == str(v2["media_id"]), MediaOwner.role == "take", MediaOwner.deleted_at.is_(None))))
        assert pins == set(B.take_media_ids(slots))

        item = await session.scalar(select(ChatItem).where(ChatItem.chat_id == chat_id))
        artifact = json.loads(item.item_metadata)["display_data"]["artifact"]
        assert artifact["by"] == "user" and artifact["revision_number"] == 2

    # The new version's live timeline already carries the saved edits.
    live = await client.post(f"/api/productions/media/{v2['media_id']}/timeline", json={})
    items = _items(live.json()["timeline"])
    assert items["intro"]["duration"] == pytest.approx(0.75)
    assert items["b"]["src_out"] == pytest.approx(0.5)
