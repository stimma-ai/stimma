"""``/api/productions``: live timeline, program, text pictures, drafts and "Save version"."""

from __future__ import annotations

import json

import subprocess

import pytest
from sqlalchemy import select

from database import Asset, AssetRevision, Chat, ChatItem, MediaItem, MediaLineage, MediaOwner, UserPreference
from productions import bundle as B
from productions.tests.app_support import (  # noqa: F401  (fixtures)
    FAILING_PROGRAM,
    PROGRAM,
    client,
    clip_media,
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

    # Words are drawn behind, frame by frame, and served by key once drawn.
    fr = items["title"]["frames"]
    token = timeline["frames_token"]
    import asyncio
    for _ in range(200):
        status = (await client.post("/api/productions/frames/status", json={"token": token, "t": 0.0})).json()
        if status["known"] and status["next"] == status["total"]:
            break
        await asyncio.sleep(0.05)
    assert status["next"] == status["total"] and not status["failed"]
    assert set(fr["full"]) | set(fr["low"] or []) <= set(status["ready"])
    png = await client.get(f"/api/productions/frame/{fr['full'][0]}.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"
    later = (await client.post("/api/productions/frames/status", json={"token": token, "since": status["next"]})).json()
    assert later["ready"] == []
    assert (await client.post("/api/productions/frames/status", json={"token": "nope"})).json() == {"known": False}
    assert (await client.get(f"/api/productions/frame/{'0' * 32}.png")).status_code == 404
    assert (await client.get("/api/productions/frame/NOTHEX.png")).status_code == 404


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
async def test_a_plain_clip_is_edited_like_any_video(client, db_session, tmp_path, productions_routes, fake_render):
    from asset_service import create_asset_from_media
    from productions.tests.app_support import clip_media

    async with db_session() as session:
        plain = await clip_media(session, tmp_path, "plain-edit", color="green")
        more = await clip_media(session, tmp_path, "plain-more", color="purple", seconds=1.0)
        asset = await create_asset_from_media(session, media_id=plain.id)
        await session.commit()
        plain_id, more_id, asset_id = plain.id, more.id, asset.id
    assert (await client.post("/api/productions/media/999999/timeline", json={})).status_code == 404
    timeline = (await client.post(f"/api/productions/media/{plain_id}/timeline", json={})).json()["timeline"]
    assert list(_items(timeline)) == ["clip"] and timeline["duration"] == pytest.approx(2.0, abs=0.05)

    # A clip put in by hand joins the video, and saving makes it the next version of the same asset.
    edits = {"added": {"zoo": {"kind": "shot", "slot": "end", "after": "clip"}, "end": {"kind": "shot", "slot": "end", "after": "clip", "src": [0, 0.5]}},
             "clips": {"end": [more_id]}}
    saved = await client.post(f"/api/productions/media/{plain_id}/revision", json={"edits": edits})
    assert saved.status_code == 200, saved.text
    v2 = saved.json()
    assert v2["asset_id"] == asset_id and v2["revision_number"] == 2
    live = (await client.post(f"/api/productions/media/{v2['media_id']}/timeline", json={})).json()["timeline"]
    # In the order they were put there: the later one right behind the clip.
    assert [i["id"] for i in next(t for t in live["tracks"] if t["id"] == "V1")["items"]] == ["clip", "end", "zoo"]
    assert live["duration"] == pytest.approx(3.5, abs=0.1)
    async with db_session() as session:
        stored = await B.load_production_source(session, v2["media_id"], "default")
        assert B.take_media_ids(stored["slots"]) == [plain_id, more_id] and "plain_clip" not in stored
        pins = set(await session.scalars(select(MediaOwner.media_id).where(
            MediaOwner.root_id == str(v2["media_id"]), MediaOwner.role == "take", MediaOwner.deleted_at.is_(None))))
        assert pins == {plain_id, more_id}


@pytest.mark.asyncio
async def test_the_editing_chat_is_kept_only_once_used(client, db_session, tmp_path, productions_routes):
    from asset_service import create_asset_from_media
    from productions.tests.app_support import clip_media

    async with db_session() as session:
        clip = await clip_media(session, tmp_path, "chat-clip", color="orange")
        asset = await create_asset_from_media(session, media_id=clip.id, title="Paper boat")
        await session.commit()
        media_id, asset_id = clip.id, asset.id

    async def listed():
        return {c["id"] for c in (await client.get("/api/chats")).json()["items"]}

    chat_id = (await client.post(f"/api/productions/media/{media_id}/edit")).json()["chat_id"]
    assert chat_id not in await listed()
    shown = (await client.get(f"/api/chats/{chat_id}/items")).json()["items"]
    assert [i["media_id"] for i in shown] == [media_id]
    # Coming back to it opens the same one, still unused.
    assert (await client.post(f"/api/productions/media/{media_id}/edit")).json()["chat_id"] == chat_id
    await client.put(f"/api/productions/assets/{asset_id}/draft", json={"edits": {}})
    assert chat_id not in await listed()
    # A change by hand keeps it, under the video's name.
    await client.put(f"/api/productions/assets/{asset_id}/draft",
                     json={"edits": {"overrides": {"clip": {"out_delta": -0.5}}}})
    assert chat_id in await listed()
    assert (await client.get(f"/api/chats/{chat_id}")).json()["name"] == "Paper boat"

    # From then on it is the video's own chat: Edit goes back to it, until it is deleted.
    again = (await client.post(f"/api/productions/media/{media_id}/edit")).json()
    assert (again["chat_id"], again["unused"]) == (chat_id, False)
    await client.delete(f"/api/chats/{chat_id}")

    # A message keeps a fresh one too.
    other = (await client.post(f"/api/productions/media/{media_id}/edit")).json()["chat_id"]
    assert other != chat_id and other not in await listed()
    sent = await client.post(f"/api/chats/{other}/items", json={"item_type": "user_message", "message_text": "Add an ending"})
    assert sent.status_code == 200, sent.text
    assert other in await listed()
    assert (await client.post("/api/productions/media/999999/edit")).status_code == 404


@pytest.mark.asyncio
async def test_a_clip_is_edited_in_the_chat_that_made_it(client, db_session, tmp_path, productions_routes):
    from productions.tests.app_support import clip_media

    async with db_session() as session:
        clip = await clip_media(session, tmp_path, "made-in-chat", color="olive")
        chat = Chat(name="Haul")
        session.add(chat)
        await session.flush()
        session.add(MediaOwner(media_id=clip.id, root_kind="chat", root_id=str(chat.id), role="chat"))
        await session.commit()
        media_id, chat_id = clip.id, chat.id
    opened = (await client.post(f"/api/productions/media/{media_id}/edit")).json()
    assert (opened["chat_id"], opened["unused"]) == (chat_id, False)
    await client.delete(f"/api/chats/{chat_id}")
    fresh = (await client.post(f"/api/productions/media/{media_id}/edit")).json()
    assert fresh["chat_id"] != chat_id and fresh["unused"] is True


@pytest.mark.asyncio
async def test_one_video_from_picked_clips(client, db_session, tmp_path, productions_routes, fake_render):
    from productions.tests.app_support import clip_media

    async with db_session() as session:
        ids = [(await clip_media(session, tmp_path, f"pick{i}", color=c, seconds=1.0)).id
               for i, c in enumerate(("red", "blue", "yellow"))]
        await session.commit()
    made = await client.post("/api/productions/compose", json={"media_ids": [ids[2], ids[0], ids[1], ids[0]]})
    assert made.status_code == 200, made.text
    body = made.json()
    live = (await client.post(f"/api/productions/media/{body['media_id']}/timeline", json={})).json()["timeline"]
    main = next(t for t in live["tracks"] if t["id"] == "V1")["items"]
    assert [i["media_id"] for i in main] == [ids[2], ids[0], ids[1]]
    async with db_session() as session:
        assert (await session.get(Asset, body["asset_id"])).deleted_at is None
        assert await B.asset_id_for_media(session, ids[0]) is None
        chat = Chat(name="Picks")
        session.add(chat)
        await session.commit()
        chat_id = chat.id
    # A clip that is not in the library yet joins it when it is edited.
    edit = (await client.post(f"/api/productions/media/{ids[0]}/edit", json={"find_chat": False})).json()
    assert edit["asset_id"] and "chat_id" not in edit
    # Made from a chat's picks, the video shows in that chat.
    in_chat = (await client.post("/api/productions/compose", json={"media_ids": ids[:2], "chat_id": chat_id})).json()
    shown = (await client.get(f"/api/chats/{chat_id}/items")).json()["items"]
    assert [i["media_id"] for i in shown] == [in_chat["media_id"]]
    assert (await client.post("/api/productions/compose", json={"media_ids": [999999]})).status_code == 422
    # It is named after the chat, and renamed at will.
    renamed = await client.put(f"/api/productions/assets/{in_chat['asset_id']}/title", json={"title": "  Three colors "})
    assert renamed.json()["title"] == "Three colors"
    assert (await client.get(f"/api/chats/{chat_id}")).json()["name"] == "Three colors"  # it had the video's name
    async with db_session() as session:
        assert (await session.get(Asset, body["asset_id"])).title == "New video"
        assert (await session.get(Asset, in_chat["asset_id"])).title == "Three colors"


@pytest.mark.asyncio
async def test_draft_get_put_delete(client, productions_routes):
    assert (await client.get("/api/productions/assets/4242/draft")).json() == {"asset_id": 4242, "edits": None, "token": None}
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
    put = await client.put(f"/api/productions/assets/{asset_id}/draft", json={"edits": {"overrides": {"b": {"out_delta": -0.5}}}})

    resp = await client.post(f"/api/productions/media/{media_id}/revision", json={
        "edits": {"overrides": {"b": {"out_delta": -0.5}}, "params": {"pace": 1.5}},
        "note": "Shorter second shot",
        "chat_id": chat_id,
        "draft": put.json()["token"],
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


@pytest.mark.asyncio
async def test_hand_order_and_removal_through_the_live_timeline_and_save(
    client, db_session, tmp_path, productions_routes, fake_render,
):
    async with db_session() as session:
        media_id, _, _, _ = await make_video(session, tmp_path, name="order")

    resp = await client.post(f"/api/productions/media/{media_id}/timeline",
                             json={"edits": {"order": ["b", "a"], "overrides": {"intro": {"hidden": True}}}})
    timeline = resp.json()["timeline"]
    v1 = next(t for t in timeline["tracks"] if t["id"] == "V1")["items"]
    assert [i["id"] for i in v1] == ["b", "a"]
    assert timeline["order"] == {"program": ["intro", "a", "b"], "hand": True}
    assert [r["id"] for r in timeline["removed"]] == ["intro"] and "title" not in _items(timeline)

    # The program's own order is saved as no order; a hand order is saved as given.
    resp = await client.post(f"/api/productions/media/{media_id}/revision",
                             json={"edits": {"order": ["intro", "a", "b"]}})
    v2 = resp.json()
    async with db_session() as session:
        assert "order" not in (await B.load_production_source(session, v2["media_id"], "default"))["edits"]
    resp = await client.post(f"/api/productions/media/{v2['media_id']}/revision", json={"edits": {"order": ["b", "intro"]}})
    v3 = resp.json()
    async with db_session() as session:
        stored = await B.load_production_source(session, v3["media_id"], "default")
    assert stored["edits"]["order"] == ["b", "intro"]
    live = (await client.post(f"/api/productions/media/{v3['media_id']}/timeline", json={})).json()["timeline"]
    assert [i["id"] for i in next(t for t in live["tracks"] if t["id"] == "V1")["items"]] == ["b", "intro", "a"]
    # A draft order of None takes it back.
    live = (await client.post(f"/api/productions/media/{v3['media_id']}/timeline",
                              json={"edits": {"order": None}})).json()["timeline"]
    assert live["order"]["hand"] is False


@pytest.mark.asyncio
async def test_frames_sprite(client, db_session, tmp_path, productions_routes):
    from PIL import Image

    from productions.tests.app_support import clip_media

    async with db_session() as session:
        clip = await clip_media(session, tmp_path, "sprite", color="red", seconds=2.0)
        await session.commit()
        clip_id, digest = clip.id, clip.file_hash
    resp = await client.get(f"/api/productions/media/{clip_id}/frames?count=4&height=36")
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"
    img = Image.open(__import__("io").BytesIO(resp.content))
    assert img.size == (4 * 64, 36)
    r, g, b = img.convert("RGB").getpixel((100, 18))
    assert r > 200 and g < 60 and b < 60
    cached = B.frames_cache_dir() / f"{digest}-4-36.jpg"
    assert cached.is_file()
    # Clamped to 1..64 frames and 24..160 pixels tall.
    big = await client.get(f"/api/productions/media/{clip_id}/frames?count=500&height=1")
    assert Image.open(__import__("io").BytesIO(big.content)).size == (64 * 43, 24)
    assert (B.frames_cache_dir() / f"{digest}-64-24.jpg").is_file()
    assert (await client.get("/api/productions/media/999999/frames")).status_code == 404

    async with db_session() as session:
        from tests.helpers.media import create_media_item

        png = tmp_path / "still.png"
        Image.new("RGB", (8, 8)).save(png)
        still = await create_media_item(session, file_path=png, file_hash="0" * 64, file_format="png", width=8,
                                        height=8, file_size=png.stat().st_size)
        await session.commit()
        still_id = still.id
    assert (await client.get(f"/api/productions/media/{still_id}/frames")).status_code == 404


@pytest.mark.asyncio
async def test_cuts_in_a_flat_video_are_found(client, db_session, tmp_path, productions_routes):
    import subprocess

    from productions.tests.app_support import clip_media, make_clip

    parts = [make_clip(tmp_path / f"cut{i}.mp4", color=c, seconds=1.0, audio=False) for i, c in enumerate(("red", "blue", "white"))]
    (tmp_path / "list.txt").write_text("".join(f"file '{p}'\n" for p in parts))
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp_path / "list.txt"),
                    "-c", "copy", str(tmp_path / "flat.mp4")], check=True)
    async with db_session() as session:
        flat = await clip_media(session, tmp_path, "flat-row", color="black")
        flat.file_path = str(tmp_path / "flat.mp4")
        one = await clip_media(session, tmp_path, "one-shot", color="pink")
        await session.commit()
        flat_id, one_id = flat.id, one.id
    cuts = (await client.get(f"/api/productions/media/{flat_id}/cuts")).json()["cuts"]
    assert cuts == pytest.approx([1.0, 2.0], abs=0.05)
    assert (await client.get(f"/api/productions/media/{one_id}/cuts")).json()["cuts"] == []
    assert (await client.get("/api/productions/media/999999/cuts")).status_code == 404


@pytest.mark.asyncio
async def test_a_save_lets_go_only_of_the_draft_it_took(client, db_session, tmp_path, productions_routes, fake_render, monkeypatch):
    async with db_session() as session:
        media_id, asset_id, _, _ = await make_video(session, tmp_path, name="kept")
        await session.commit()
    url = f"/api/productions/assets/{asset_id}/draft"
    mine, other = ({"overrides": {"b": {"out_delta": d}}} for d in (-0.5, -0.25))
    token = (await client.put(url, json={"edits": mine})).json()["token"]
    assert (await client.get(url)).json()["token"] == token
    # Written again while it renders, even with the very same words: it is another writing.
    render = fake_render.render_timeline

    async def slow(*args, **kwargs):
        await client.put(url, json={"edits": written})
        return await render(*args, **kwargs)

    monkeypatch.setattr(fake_render, "render_timeline", slow)
    for written in (other, mine):
        saved = await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": mine, "draft": token})
        assert saved.status_code == 200, saved.text
        async with db_session() as session:
            assert (await B.get_draft(session, asset_id))["overrides"] == written["overrides"]
    monkeypatch.setattr(fake_render, "render_timeline", render)
    # A save that says nothing of a draft leaves it, and so does letting go of one that is not there any more.
    await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": mine})
    assert (await client.delete(url, params={"token": token})).json()["deleted"] is False
    async with db_session() as session:
        assert await B.get_draft(session, asset_id) is not None
        _, now = await B.read_draft(session, asset_id)
    await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": mine, "draft": now})
    async with db_session() as session:
        assert await B.get_draft(session, asset_id) is None


@pytest.mark.asyncio
async def test_a_draft_is_whole_over_an_older_version_and_one_from_before_tokens_has_one(client, db_session, tmp_path, productions_routes, fake_render):
    async with db_session() as session:
        media_id, asset_id, _, _ = await make_video(session, tmp_path, name="older")
        session.add(UserPreference(key=B.draft_key(asset_id), value=json.dumps({"edits": {"overrides": {"b": {"out_delta": -0.5}}}})))
        await session.commit()
    url = f"/api/productions/assets/{asset_id}/draft"
    edits = {"overrides": {"b": {"out_delta": -0.5}}}
    old = (await client.get(url, params={"media_id": media_id})).json()
    assert old["edits"]["overrides"] == edits["overrides"] and old["token"]
    # The newest version has these already; the one before it has not.
    await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": edits})
    assert (await client.get(url, params={"media_id": media_id})).json()["edits"]["overrides"] == edits["overrides"]
    assert (await client.get(url)).json()["edits"] is None
    # Looked at over the newest it is still there for the older one, the very same writing of it.
    assert (await client.get(url, params={"media_id": media_id})).json() == old


@pytest.mark.asyncio
async def test_changes_can_be_saved_as_a_video_of_their_own(client, db_session, tmp_path, productions_routes, fake_render):
    async with db_session() as session:
        media_id, asset_id, _, _ = await make_video(session, tmp_path, name="fork")
        (await session.get(Asset, asset_id)).title = "Night market"
        await session.commit()
    edits = {"overrides": {"b": {"hidden": True}}}
    token = (await client.put(f"/api/productions/assets/{asset_id}/draft", json={"edits": edits})).json()["token"]
    saved = await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": edits, "as_new_asset": True, "draft": token})
    assert saved.status_code == 200, saved.text
    new = saved.json()
    assert new["asset_id"] != asset_id and new["revision_number"] == 1
    async with db_session() as session:
        assert (await session.get(Asset, new["asset_id"])).title == "Night market copy"
        original = await session.get(Asset, asset_id)
        assert (await session.get(AssetRevision, original.current_revision_id)).primary_media_id == media_id
        assert await B.get_draft(session, asset_id) is None
    live = (await client.post(f"/api/productions/media/{new['media_id']}/timeline", json={})).json()["timeline"]
    assert "b" not in _items(live)


@pytest.mark.asyncio
async def test_a_copy_leaves_the_video_and_its_unsaved_changes_alone(client, db_session, tmp_path, productions_routes, fake_render):
    async with db_session() as session:
        media_id, asset_id, _, _ = await make_video(session, tmp_path, name="copied")
        await session.commit()
    edits = {"overrides": {"b": {"hidden": True}}}
    await client.put(f"/api/productions/assets/{asset_id}/draft", json={"edits": edits})
    made = [(await client.post(f"/api/productions/media/{media_id}/revision", json={"as_new_asset": True})).json() for _ in range(2)]
    assert len({asset_id, *(m["asset_id"] for m in made)}) == 3
    async with db_session() as session:
        assert (await B.get_draft(session, asset_id))["overrides"] == edits["overrides"]
    live = (await client.post(f"/api/productions/media/{made[1]['media_id']}/timeline", json={})).json()["timeline"]
    assert "b" in _items(live)


@pytest.mark.asyncio
async def test_loudness_of_clips(client, db_session, tmp_path, productions_routes):
    async with db_session() as session:
        tone = (await clip_media(session, tmp_path, "loud-tone")).id
        none = (await clip_media(session, tmp_path, "loud-none", audio=False)).id
        await session.commit()
    answer = await client.get("/api/productions/loudness", params={"media_ids": f"{tone},{none},999999"})
    assert answer.status_code == 200, answer.text
    levels = answer.json()["levels"]
    assert -30 < levels[str(tone)] < -10 and levels[str(none)] is None and len(levels) == 2
    assert (await client.get("/api/productions/loudness", params={"media_ids": "x"})).status_code == 422
    peaks = (await client.get(f"/api/productions/media/{tone}/peaks")).content
    assert abs(len(peaks) - 120) <= 4 and max(peaks) > 10
    assert (await client.get(f"/api/productions/media/{none}/peaks")).content == b""


@pytest.mark.asyncio
async def test_a_voice_without_its_pauses(client, db_session, tmp_path, productions_routes):
    from tests.helpers.media import create_media_item

    path = tmp_path / "voice.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='0.4*sin(880*t)*(lt(t,1)+gt(t,2.5))':d=3.5:s=16000", str(path)], check=True)
    async with db_session() as session:
        voice = (await create_media_item(session, file_path=path, file_hash="voice-gap", file_format="wav", duration=3.5)).id
        await session.commit()
    made = (await client.post(f"/api/productions/media/{voice}/tighten")).json()
    assert made["media_id"] not in (None, voice) and made["before"] == 3.5 and 2.0 <= made["after"] <= 2.4
    # Only the part that is used, and nothing when it has no pause.
    assert (await client.post(f"/api/productions/media/{voice}/tighten", params={"end": 0.9})).json()["media_id"] is None


@pytest.mark.asyncio
async def test_a_captioned_line_changed_to_a_recording_nobody_listened_to_shows_and_exports(
    client, db_session, tmp_path, productions_routes, monkeypatch,
):
    import speech.listen
    from productions.tests.app_support import make_clip
    from speech.listen import Speech, Word
    from speech.store import store_speech
    from tests.helpers.media import create_media_item

    said = Speech("words", [Word("Good", 0.1, 0.4, 0.9, True), Word("morning.", 0.45, 0.9, 0.9, True)])

    async def recording(session, name):
        path = make_clip(tmp_path / f"{name}.mp4", seconds=1.0, audio=True)
        sound = tmp_path / f"{name}.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vn", str(sound)], check=True)
        return await create_media_item(session, file_path=sound, file_hash=name, file_format="wav", duration=1.0)

    async with db_session() as session:
        first, second = await recording(session, "take-one"), await recording(session, "take-two")
        await session.commit()
        first_id, second_id = first.id, second.id
    await store_speech(db_session, first_id, said)
    async with db_session() as session:
        takes = [await B.take_record(await session.get(MediaItem, i), take_id=f"t{n}", label=None, marks=None, session=session)
                 for n, i in enumerate((first_id, second_id), 1)]
        media_id, _, _, before = await make_video(session, tmp_path, name="lines", slots={"line": {"kind": "audio", "takes": takes}}, program=(
            "@production(width=320, height=180, fps=24)\ndef build(p):\n    a = p.card('a', dur=1.5)\n"
            "    line = p.audio('vo', 'line', at=0.2)\n    p.captions('cap', line)\n"))
    assert _items(before)["cap"]["element"]["words"] == ["Good", "morning."]

    edits = {"takes": {"line": "t2"}}
    live = (await client.post(f"/api/productions/media/{media_id}/timeline", json={"edits": edits})).json()
    assert live["ok"], live
    assert _items(live["timeline"])["cap"]["element"]["words"] == [] and live["timeline"]["unheard"] == [second_id]
    # A save listens first. When that fails, it is saved without.
    async def cap_of(video, asked):
        timeline = (await client.post(f"/api/productions/media/{video}/timeline", json={"edits": asked})).json()["timeline"]
        return _items(timeline)["cap"]["element"]["words"]

    def failing(path, *, text=None):
        raise RuntimeError("no ears")

    monkeypatch.setattr(speech.listen, "get_listener", lambda: failing)
    saved = await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": edits})
    assert saved.status_code == 200, saved.text
    assert await cap_of(saved.json()["media_id"], {}) == []
    monkeypatch.setattr(speech.listen, "get_listener", lambda: lambda path, *, text=None: said)
    copy = await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": edits})
    async with db_session() as session:
        stored = await B.load_production_source(session, copy.json()["media_id"], "default")
    assert stored["slots"]["line"]["takes"][1]["words"] == [["Good", 0.1, 0.4], ["morning.", 0.45, 0.9]]

    # They come when the words do, in what was saved without them as well.
    for video, asked in ((media_id, edits), (saved.json()["media_id"], {})):
        live = (await client.post(f"/api/productions/media/{video}/timeline", json={"edits": asked})).json()
        cap = _items(live["timeline"])["cap"]["element"]
        assert cap["words"] == ["Good", "morning."] and cap["times"] == pytest.approx([0.1, 0.45], abs=1 / 48)
        assert "unheard" not in live["timeline"]


@pytest.mark.asyncio
async def test_captions_put_in_by_hand_come_when_their_words_do_and_are_saved(client, db_session, tmp_path, productions_routes, monkeypatch):
    import speech.listen
    from productions.tests.app_support import clip_media
    from speech.listen import Speech, Word
    from speech.store import store_speech

    async with db_session() as session:
        talk, still = await clip_media(session, tmp_path, "talk", color="red", seconds=1.5), await clip_media(session, tmp_path, "hum", color="blue", seconds=1.5)
        await session.commit()
        talk_id, hum_id = talk.id, still.id
        slots = {"talk": await B.add_takes(None, [(talk, None, None)]), "hum": await B.add_takes(None, [(still, None, None)])}
        media_id, _, _, _ = await make_video(session, tmp_path, name="talking", slots=slots, program=(
            "@production(width=320, height=180, fps=24)\ndef build(p):\n    p.shot('a', 'talk')\n    p.shot('b', 'hum')\n"))
    edits = {"added": {"c1": {"kind": "captions", "voice": "a"}, "c2": {"kind": "captions", "voice": "b"}}}

    async def live(video=media_id, asked=edits):
        got = (await client.post(f"/api/productions/media/{video}/timeline", json={"edits": asked})).json()
        assert got["ok"], got
        return got["timeline"]

    before = await live()
    assert _items(before)["c1"]["element"]["words"] == [] and before["unheard"] == [talk_id, hum_id]
    # Nobody speaks in the second: it has none, and is not asked about again.
    await store_speech(db_session, hum_id, Speech("none", []))
    now = await live()
    assert "c2" not in _items(now) and now["unheard"] == [talk_id]
    # A save listens to the other first, and what it wrote keeps the words.
    said = Speech("words", [Word("Good", 0.2, 0.5, 0.9, True), Word("morning.", 0.55, 1.0, 0.9, True)])
    monkeypatch.setattr(speech.listen, "get_listener", lambda: lambda path, *, text=None: said)
    saved = await client.post(f"/api/productions/media/{media_id}/revision", json={"edits": edits})
    assert saved.status_code == 200, saved.text
    async with db_session() as session:
        stored = await B.load_production_source(session, saved.json()["media_id"], "default")
    assert stored["edits"]["added"]["c1"] == edits["added"]["c1"]
    assert stored["slots"]["talk"]["takes"][0]["words"] == [["Good", 0.2, 0.5], ["morning.", 0.55, 1.0]]
    after = await live(saved.json()["media_id"], {})
    caps = _items(after)["c1"]
    assert caps["element"]["words"] == ["Good", "morning."] and caps["start"] == pytest.approx(0.2, abs=1 / 24) and "unheard" not in after
