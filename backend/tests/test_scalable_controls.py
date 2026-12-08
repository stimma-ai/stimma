"""Controls on Scalable Images: preview, save a version, sidecar palettes, palette library."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import func, select

from asset_service import create_asset_from_media
from database import (
    Asset,
    AssetRevision,
    Chat,
    ChatItem,
    MediaAction,
    MediaItem,
    MediaLineage,
    MediaOwner,
)
from scalable_image_bundle import attach_scalable_source, load_scalable_source
from scalable_image_worker import run_scalable_worker
from storage_service import stage_managed_media
from tests.helpers.media import create_media_item

PROGRAM = '''\
import doodla as dd

@dd.program(size=(300, 200))
def swatch(
    p,
    ground: dd.Color = "#336699",
    ink: dd.Color = "#f0e0c0",
    title: str = "HELLO",
    photo: dd.Image | None = None,
    work: int = 0,
):
    total = 0
    for i in range(work):
        total += i
    p.background(ground)
    if photo is not None:
        p.image(photo, 0, 0, p.width * 0.5, p.height * 0.5, fit=dd.COVER)
    p.fill(ink)
    p.text(title, x=p.width * 0.1, y=p.height * 0.8, font="Inter", font_size=p.height * 0.15)
'''

PALETTES = [
    {"name": "Harbor", "colors": {"ground": "#336699", "ink": "#f0e0c0"}},
    {"name": "Moss", "colors": {"ground": "#2f4f2f", "ink": "#e8e4d0"}},
]


async def _make_scalable(db_session, tmp_path: Path, name: str, *, asset: bool = True, palettes=PALETTES):
    """A rendered Scalable Image (300 px long edge) as media, optionally promoted to an asset."""
    out = tmp_path / f"{name}.png"
    sizing = {"long_edge": 300}
    res = await run_scalable_worker({
        "mode": "render",
        "program_source": PROGRAM,
        "filename": "swatch.py",
        "output_path": str(out),
        **sizing,
    })
    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=out,
            file_hash=hashlib.sha256(out.read_bytes()).hexdigest(),
            width=res["width"],
            height=res["height"],
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session,
            media=item,
            profile_id="default",
            program_source=PROGRAM,
            filename="swatch.py",
            worker_result=res,
            pinned_media={},
            font_files=[],
            render_sizing=sizing,
            palettes=palettes,
        )
        asset_id = None
        if asset:
            asset_id = (await create_asset_from_media(session, media_id=item.id, title="Swatch")).id
        await session.commit()
        return item.id, asset_id


def _png(resp) -> Image.Image:
    assert resp.headers["content-type"] == "image/png"
    return Image.open(io.BytesIO(resp.content)).convert("RGB")


async def _counts(db_session) -> tuple[int, int]:
    async with db_session() as session:
        return (
            await session.scalar(select(func.count(MediaItem.id))),
            await session.scalar(select(func.count(MediaAction.id))),
        )


@pytest.mark.asyncio
async def test_preview_applies_props_clamps_size_and_saves_nothing(client, db_session, tmp_path):
    media_id, _ = await _make_scalable(db_session, tmp_path, "preview")
    photo_path = tmp_path / "photo.png"
    Image.new("RGB", (40, 40), (255, 255, 0)).save(photo_path)
    async with db_session() as session:
        photo = await create_media_item(
            session, file_path=photo_path, file_hash="controls-photo", width=40, height=40,
        )
        await session.commit()
        photo_id = photo.id
    before = await _counts(db_session)

    resp = await client.post(
        f"/api/media/{media_id}/scalable-preview",
        json={"props": {"ground": "#ff0000"}, "long_edge": 10},
    )
    assert resp.status_code == 200, resp.text
    img = _png(resp)
    assert max(img.size) == 64
    assert img.getpixel((img.width - 2, 2)) == (255, 0, 0)
    assert int(resp.headers["X-Render-Ms"]) > 0

    resp = await client.post(
        f"/api/media/{media_id}/scalable-preview",
        json={"props": {"photo": {"media_id": photo_id}}, "long_edge": 99999},
    )
    assert resp.status_code == 200, resp.text
    img = _png(resp)
    assert max(img.size) == 2560
    assert img.getpixel((10, 10)) == (255, 255, 0)
    # The stored ground color still applies where nothing overrides it.
    assert img.getpixel((img.width - 4, 4)) == (0x33, 0x66, 0x99)

    assert await _counts(db_session) == before

    bad = await client.post(f"/api/media/{media_id}/scalable-preview", json={"props": {"nope": 1}, "long_edge": 300})
    assert bad.status_code == 422
    assert "nope" in bad.json()["detail"]
    missing_img = await client.post(
        f"/api/media/{media_id}/scalable-preview",
        json={"props": {"photo": {"media_id": 987654}}, "long_edge": 300},
    )
    assert missing_img.status_code == 422
    assert (await client.post("/api/media/987654/scalable-preview", json={"long_edge": 300})).status_code == 404
    assert (await client.post(f"/api/media/{photo_id}/scalable-preview", json={"long_edge": 300})).status_code == 400


@pytest.mark.asyncio
async def test_preview_latest_wins_per_asset(client, db_session, tmp_path):
    media_id, _ = await _make_scalable(db_session, tmp_path, "latest")
    url = f"/api/media/{media_id}/scalable-preview"

    slow = asyncio.create_task(client.post(url, json={"props": {"work": 400_000_000}, "long_edge": 200}))
    await asyncio.sleep(0.6)
    fast = await client.post(url, json={"props": {"ground": "#00ff00"}, "long_edge": 200})
    stale = await asyncio.wait_for(slow, timeout=10)

    assert fast.status_code == 200, fast.text
    assert stale.status_code == 409, stale.text


@pytest.mark.asyncio
async def test_preview_cancels_render_when_client_leaves(db_session, tmp_path, monkeypatch):
    import routes.scalable_images as routes_mod

    media_id, _ = await _make_scalable(db_session, tmp_path, "disconnect")
    cancelled = asyncio.Event()
    real_worker = routes_mod.run_scalable_worker

    async def watching_worker(request, **kwargs):
        try:
            return await real_worker(request, **kwargs)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(routes_mod, "run_scalable_worker", watching_worker)

    class LeavingRequest:
        def __init__(self):
            self.calls = 0

        async def is_disconnected(self):
            self.calls += 1
            return self.calls >= 2

    async with db_session() as session:
        resp = await asyncio.wait_for(
            routes_mod.scalable_preview(
                media_id,
                routes_mod.ScalablePreviewRequest(props={"work": 400_000_000}, long_edge=200),
                LeavingRequest(),
                session,
            ),
            timeout=10,
        )
    assert resp.status_code == 499
    await asyncio.wait_for(cancelled.wait(), timeout=5)


@pytest.mark.asyncio
async def test_preview_concurrency_is_capped(db_session, tmp_path, monkeypatch):
    import routes.scalable_images as routes_mod

    media_ids = [(await _make_scalable(db_session, tmp_path, f"cap{i}", asset=False))[0] for i in range(4)]
    running = 0
    peak = 0

    async def counting_worker(request, **kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.2)
            Image.new("RGB", (8, 8)).save(request["output_path"])
            return {"width": 8, "height": 8}
        finally:
            running -= 1

    monkeypatch.setattr(routes_mod, "run_scalable_worker", counting_worker)

    class StayingRequest:
        async def is_disconnected(self):
            return False

    async def one(mid):
        async with db_session() as session:
            return await routes_mod.scalable_preview(
                mid, routes_mod.ScalablePreviewRequest(long_edge=100), StayingRequest(), session,
            )

    results = await asyncio.gather(*(one(mid) for mid in media_ids))
    assert all(r.status_code == 200 for r in results)
    assert peak == routes_mod.PREVIEW_CONCURRENCY


@pytest.mark.asyncio
async def test_save_version_carries_sidecar_and_prefixes_older_versions(client, db_session, tmp_path, monkeypatch):
    from utils.websocket import ws_manager

    events: list[tuple[str, dict]] = []

    async def capture(event, data=None, *args, **kwargs):
        events.append((event, data))

    monkeypatch.setattr(ws_manager, "broadcast", capture)

    media_id, asset_id = await _make_scalable(db_session, tmp_path, "save")
    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision",
        json={
            "props": {"ground": "#2f4f2f", "ink": "#e8e4d0"},
            "note": "Colors → Moss",
            "palette": {"name": "No. 12", "colors": ["#E8E4D0", "#2f4f2f"]},
        },
    )
    assert resp.status_code == 200, resp.text
    v2 = resp.json()
    assert v2["asset_id"] == asset_id
    assert v2["revision_number"] == 2
    assert v2["note"] == "Colors → Moss"
    assert v2["media_id"] != media_id
    assert ("asset_current_revision_changed", {
        "asset_id": asset_id, "revision_id": v2["revision_id"], "media_id": v2["media_id"],
    }) in events

    async with db_session() as session:
        asset = await session.get(Asset, asset_id)
        assert asset.current_revision_id == v2["revision_id"]
        loaded = await load_scalable_source(session, v2["media_id"], "default")
        assert loaded.bundle["palettes"] == PALETTES
        assert loaded.bundle["palette"] == {"name": "No. 12", "colors": ["#e8e4d0", "#2f4f2f"]}
        assert set(loaded.bundle["render_cost"]) == {"ms", "width", "height"}
        assert loaded.bundle["render_cost"]["width"] == 300
        assert loaded.bundle["render_sizing"] == {"long_edge": 300}
        new_media = await session.get(MediaItem, v2["media_id"])
        assert new_media.tool_id == "scalable_image"
        assert json.loads(new_media.generation_metadata)["tool_id"] == "scalable_image"
        assert await session.scalar(select(MediaLineage.id).where(
            MediaLineage.media_id == v2["media_id"], MediaLineage.source_media_id == media_id,
        ))
        assert not (await session.scalars(select(MediaOwner).where(
            MediaOwner.media_id == v2["media_id"], MediaOwner.root_kind == "upload",
            MediaOwner.deleted_at.is_(None),
        ))).all()
        action = await session.scalar(
            select(MediaAction).where(MediaAction.media_id == media_id, MediaAction.action == "edited")
        )
        assert action is not None and json.loads(action.detail)["result_media_id"] == v2["media_id"]

        with Image.open(new_media.file_path) as img:
            assert img.convert("RGB").getpixel((img.width - 2, 2)) == (0x2F, 0x4F, 0x2F)

    # A palette whose colors are not on the image is not recorded.
    resp = await client.post(
        f"/api/media/{v2['media_id']}/scalable-revision",
        json={"props": {"ink": "#ffffff"}, "palette": {"name": "No. 12", "colors": ["#e8e4d0", "#2f4f2f"]}},
    )
    assert resp.status_code == 200, resp.text
    v3 = resp.json()
    assert v3["note"] == "Changed by hand"
    async with db_session() as session:
        loaded = await load_scalable_source(session, v3["media_id"], "default")
        assert "palette" not in loaded.bundle
        assert loaded.bundle["palettes"] == PALETTES

    # Saving from an older version branches and says where it came from.
    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision",
        json={"props": {"title": "AGAIN"}, "note": "Title → AGAIN"},
    )
    assert resp.status_code == 200, resp.text
    v4 = resp.json()
    assert v4["revision_number"] == 4
    assert v4["note"] == "From version 1 · Title → AGAIN"
    async with db_session() as session:
        rev = await session.get(AssetRevision, v4["revision_id"])
        assert rev.note == "From version 1 · Title → AGAIN"
        assert rev.parent_revision_id == (await session.scalar(
            select(AssetRevision.id).where(AssetRevision.primary_media_id == media_id)
        ))


@pytest.mark.asyncio
async def test_save_as_new_asset_and_chat_item(client, db_session, tmp_path, monkeypatch):
    from utils.websocket import ws_manager

    events: list[tuple[str, dict]] = []

    async def capture(event, data=None, *args, **kwargs):
        events.append((event, data))

    monkeypatch.setattr(ws_manager, "broadcast", capture)
    media_id, asset_id = await _make_scalable(db_session, tmp_path, "fork")
    async with db_session() as session:
        chat = Chat(name="Controls")
        session.add(chat)
        await session.commit()
        chat_id = chat.id

    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision",
        json={"props": {"title": "FORK"}, "note": "Title → FORK", "as_new_asset": True, "chat_id": chat_id},
    )
    assert resp.status_code == 200, resp.text
    fork = resp.json()
    assert fork["asset_id"] != asset_id
    assert fork["revision_number"] == 1
    assert fork["note"] == "Title → FORK"

    async with db_session() as session:
        original = await session.get(Asset, asset_id)
        assert (await session.get(AssetRevision, original.current_revision_id)).primary_media_id == media_id
        rev = await session.get(AssetRevision, fork["revision_id"])
        assert rev.note == "Title → FORK"
        item = await session.scalar(
            select(ChatItem).where(ChatItem.chat_id == chat_id, ChatItem.item_type == "media_display")
        )
        assert item is not None
        artifact = json.loads(item.item_metadata)["display_data"]["artifact"]
        assert artifact == {
            "asset_id": fork["asset_id"],
            "revision_id": fork["revision_id"],
            "revision_number": 1,
            "note": "Title → FORK",
            "title": None,
            "by": "user",
        }
        assert item.media_id == fork["media_id"]
    names = [name for name, _ in events]
    assert "chat_item_created" in names
    assert ("asset_created", {
        "asset_id": fork["asset_id"], "revision_id": fork["revision_id"], "media_id": fork["media_id"],
    }) in events

    # A chat that is not there is refused before anything renders.
    before = await _counts(db_session)
    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision", json={"props": {}, "chat_id": 987654},
    )
    assert resp.status_code == 404
    assert await _counts(db_session) == before


@pytest.mark.asyncio
async def test_unsaved_controls_reach_the_agent_on_any_revision(db_session, tmp_path):
    from agent.v2.system_reminders import build_artifact_context_reminder

    media_id, asset_id = await _make_scalable(db_session, tmp_path, "reminder")
    async with db_session() as session:
        asset = await session.get(Asset, asset_id)
        context = {"asset_id": asset_id, "revision_id": asset.current_revision_id, "revision_number": 1}
        assert await build_artifact_context_reminder(session, context) is None
        text = await build_artifact_context_reminder(session, {
            **context,
            "unsaved_props": {"ground": "#aa0000"},
            "unsaved_note": "Ground → red",
        })
        assert text is not None
        assert '"ground": "#aa0000"' in text
        assert "Ground → red" in text
        assert f"stimma.draw.rerender({media_id}" in text
        assert "not its latest version" not in text


STRIPS = '''\
import doodla as dd

@dd.program(size=(200, 100))
def strips(
    p,
    inks: list[dd.Color] = ["#ff0000", "#00ff00"],
    photos: list[dd.Image] = [],
    ground: dd.Color = "#123456",
    label: str = "A",
):
    p.background("#ff0000" if p.seed % 2 else "#0000ff")
    p.fill(ground)
    p.rect(p.width * 0.5, 0, p.width * 0.5, p.height)
    for i, photo in enumerate(photos):
        p.image(photo, i * 20, 0, 20, 20)
'''


async def _make_strips(db_session, tmp_path: Path, name: str):
    """A Scalable Image of STRIPS with two pinned photos, as an asset."""
    photo_paths = []
    for i, rgb in enumerate([(255, 255, 0), (0, 255, 255)]):
        path = tmp_path / f"{name}-photo{i}.png"
        Image.new("RGB", (20, 20), rgb).save(path)
        photo_paths.append(path)
    out = tmp_path / f"{name}.png"
    res = await run_scalable_worker({
        "mode": "render",
        "program_source": STRIPS,
        "filename": "strips.py",
        "staged_images": {"photos": [str(p) for p in photo_paths]},
        "output_path": str(out),
        "long_edge": 200,
    })
    async with db_session() as session:
        photo_ids = []
        for path in photo_paths:
            photo = await create_media_item(
                session, file_path=path, file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
                width=20, height=20,
            )
            await stage_managed_media(session, media=photo, profile_id="default")
            photo_ids.append(photo.id)
        item = await create_media_item(
            session, file_path=out, file_hash=hashlib.sha256(out.read_bytes()).hexdigest(),
            width=res["width"], height=res["height"],
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session, media=item, profile_id="default", program_source=STRIPS, filename="strips.py",
            worker_result=res, pinned_media={"photos": photo_ids}, font_files=[],
            render_sizing={"long_edge": 200},
        )
        asset_id = (await create_asset_from_media(session, media_id=item.id, title="Strips")).id
        await session.commit()
        return item.id, asset_id


@pytest.mark.asyncio
async def test_changed_seed_reaches_preview_and_saved_version(client, db_session, tmp_path):
    media_id, _ = await _make_strips(db_session, tmp_path, "seed")
    async with db_session() as session:
        assert (await load_scalable_source(session, media_id, "default")).bundle["seed"] == 0

    resp = await client.post(f"/api/media/{media_id}/scalable-preview", json={"props": {"seed": 1}, "long_edge": 200})
    assert resp.status_code == 200, resp.text
    img = _png(resp)
    assert img.getpixel((2, img.height - 2)) == (255, 0, 0)

    resp = await client.post(f"/api/media/{media_id}/scalable-revision", json={"props": {"seed": 1}})
    assert resp.status_code == 200, resp.text
    saved = resp.json()
    async with db_session() as session:
        loaded = await load_scalable_source(session, saved["media_id"], "default")
        assert loaded.bundle["seed"] == 1
        new_media = await session.get(MediaItem, saved["media_id"])
        with Image.open(new_media.file_path) as img:
            assert img.convert("RGB").getpixel((2, img.height - 2)) == (255, 0, 0)


@pytest.mark.asyncio
async def test_overlay_of_changed_props_keeps_lists_and_color_form(client, db_session, tmp_path):
    media_id, _ = await _make_strips(db_session, tmp_path, "overlay")
    async with db_session() as session:
        before = (await load_scalable_source(session, media_id, "default")).bundle

    resp = await client.post(f"/api/media/{media_id}/scalable-preview", json={"props": {}, "long_edge": 100})
    assert resp.status_code == 200, resp.text

    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision", json={"props": {"label": "B", "ground": "#ff0000"}},
    )
    assert resp.status_code == 200, resp.text
    async with db_session() as session:
        after = (await load_scalable_source(session, resp.json()["media_id"], "default")).bundle
    assert after["props"]["label"] == "B"
    assert after["pinned_media"] == before["pinned_media"]
    assert after["props"]["photos"] == before["props"]["photos"]
    assert after["props"]["inks"] == before["props"]["inks"]
    # A changed color is stored the way the version stored its colors.
    assert type(after["props"]["ground"]) is type(before["props"]["ground"])
    assert after["props"]["ground"] == [255.0, 0.0, 0.0, 255.0]


@pytest.mark.asyncio
async def test_save_keeps_the_source_palette_while_its_colors_match(client, db_session, tmp_path):
    media_id, _ = await _make_scalable(db_session, tmp_path, "keep-palette")
    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision",
        json={"props": {"ground": "#2f4f2f", "ink": "#e8e4d0"}, "palette": {"name": "Moss", "colors": ["#2f4f2f", "#e8e4d0"]}},
    )
    v2 = resp.json()
    resp = await client.post(f"/api/media/{v2['media_id']}/scalable-revision", json={"props": {"title": "BYE"}})
    assert resp.status_code == 200, resp.text
    v3 = resp.json()
    resp = await client.post(f"/api/media/{v3['media_id']}/scalable-revision", json={"props": {"ink": "#ffffff"}})
    assert resp.status_code == 200, resp.text
    v4 = resp.json()
    async with db_session() as session:
        assert (await load_scalable_source(session, v3["media_id"], "default")).bundle["palette"] == {
            "name": "Moss", "colors": ["#2f4f2f", "#e8e4d0"],
        }
        assert "palette" not in (await load_scalable_source(session, v4["media_id"], "default")).bundle


@pytest.mark.asyncio
async def test_preview_slow_to_load_does_not_displace_a_newer_one(db_session, tmp_path, monkeypatch):
    import routes.scalable_images as routes_mod

    media_id, _ = await _make_scalable(db_session, tmp_path, "slow-load")
    real_revision_of = routes_mod._revision_of
    calls = 0

    async def slow_first_revision_of(session, mid):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(0.8)
        return await real_revision_of(session, mid)

    monkeypatch.setattr(routes_mod, "_revision_of", slow_first_revision_of)

    class StayingRequest:
        async def is_disconnected(self):
            return False

    async def one(props):
        async with db_session() as session:
            try:
                resp = await routes_mod.scalable_preview(
                    media_id, routes_mod.ScalablePreviewRequest(props=props, long_edge=100),
                    StayingRequest(), session,
                )
                return resp.status_code
            except routes_mod.HTTPException as exc:
                return exc.status_code

    older = asyncio.create_task(one({"ground": "#000000"}))
    await asyncio.sleep(0.1)
    newer = await one({"ground": "#ffffff"})
    assert newer == 200
    assert await asyncio.wait_for(older, timeout=10) == 409


@pytest.mark.asyncio
async def test_preview_stops_its_render_when_checking_the_client_fails(db_session, tmp_path, monkeypatch):
    import routes.scalable_images as routes_mod

    media_id, _ = await _make_scalable(db_session, tmp_path, "check-fails")
    cancelled = asyncio.Event()
    real_worker = routes_mod.run_scalable_worker

    async def watching_worker(request, **kwargs):
        try:
            return await real_worker(request, **kwargs)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(routes_mod, "run_scalable_worker", watching_worker)

    class BrokenRequest:
        async def is_disconnected(self):
            raise RuntimeError("connection check failed")

    async with db_session() as session:
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(
                routes_mod.scalable_preview(
                    media_id,
                    routes_mod.ScalablePreviewRequest(props={"work": 400_000_000}, long_edge=200),
                    BrokenRequest(),
                    session,
                ),
                timeout=10,
            )
    # Stopped before the route returned, not left running.
    assert cancelled.is_set()
    assert not routes_mod._preview_inflight


def _during_save_render(monkeypatch, action):
    """Run ``action()`` once, after the save's render and before the save writes."""
    import routes.scalable_images as routes_mod

    real_render = routes_mod._render_png
    state = {"done": False}

    async def render_then_act(request, timeout):
        result = await real_render(request, timeout)
        if not state["done"] and request.get("mode") == "render":
            state["done"] = True
            await action()
        return result

    monkeypatch.setattr(routes_mod, "_render_png", render_then_act)


@pytest.mark.asyncio
async def test_save_judges_the_asset_after_rendering(client, db_session, tmp_path, monkeypatch):
    media_id, asset_id = await _make_scalable(db_session, tmp_path, "race")

    async def another_save():
        resp = await client.post(f"/api/media/{media_id}/scalable-revision", json={"props": {"title": "OTHER"}})
        assert resp.status_code == 200, resp.text

    _during_save_render(monkeypatch, another_save)
    resp = await client.post(f"/api/media/{media_id}/scalable-revision", json={"props": {"title": "MINE"}, "note": "Mine"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["note"] == "From version 1 · Mine"

    async def trash():
        async with db_session() as session:
            asset = await session.get(Asset, asset_id)
            asset.deleted_at = asset.updated_at
            await session.commit()

    _during_save_render(monkeypatch, trash)
    async with db_session() as session:
        revisions = await session.scalar(select(func.count(AssetRevision.id)).where(AssetRevision.asset_id == asset_id))
    resp = await client.post(f"/api/media/{media_id}/scalable-revision", json={"props": {"title": "LATE"}})
    assert resp.status_code == 409, resp.text
    async with db_session() as session:
        assert await session.scalar(
            select(func.count(AssetRevision.id)).where(AssetRevision.asset_id == asset_id)
        ) == revisions


@pytest.mark.asyncio
async def test_save_with_a_chat_gone_mid_save_leaves_the_asset_alone(client, db_session, tmp_path, monkeypatch):
    media_id, asset_id = await _make_scalable(db_session, tmp_path, "chat-gone")
    async with db_session() as session:
        chat = Chat(name="Controls")
        session.add(chat)
        await session.commit()
        chat_id = chat.id
        head = (await session.get(Asset, asset_id)).current_revision_id

    async def delete_chat():
        async with db_session() as session:
            gone = await session.get(Chat, chat_id)
            gone.deleted_at = gone.created_at
            await session.commit()

    _during_save_render(monkeypatch, delete_chat)
    resp = await client.post(
        f"/api/media/{media_id}/scalable-revision", json={"props": {"title": "GONE"}, "chat_id": chat_id},
    )
    assert resp.status_code == 404, resp.text
    async with db_session() as session:
        assert (await session.get(Asset, asset_id, populate_existing=True)).current_revision_id == head
        assert await session.scalar(select(func.count(ChatItem.id)).where(ChatItem.chat_id == chat_id)) == 0


@pytest.mark.asyncio
async def test_unsaved_seed_reaches_the_agent_as_its_own_argument(db_session, tmp_path):
    from agent.v2.system_reminders import build_artifact_context_reminder

    media_id, asset_id = await _make_scalable(db_session, tmp_path, "seed-reminder")
    async with db_session() as session:
        asset = await session.get(Asset, asset_id)
        text = await build_artifact_context_reminder(session, {
            "asset_id": asset_id,
            "revision_id": asset.current_revision_id,
            "revision_number": 1,
            "unsaved_props": {"ground": "#aa0000", "seed": 7},
        })
    assert f"stimma.draw.rerender({media_id}, props={{**these_values, **your_changes}}, seed=7)" in text
    assert '"seed"' not in text
    assert "not inside props" in text


def _write_palette_pack(root: Path) -> Path:
    pack = root / "test-palettes"
    (pack / "palettes").mkdir(parents=True)
    (pack / "stimpack.json").write_text(json.dumps({
        "name": "test-palettes",
        "display_name": "Test Palettes",
        "description": "Fixture stimpack with palettes",
        "version": "1",
        "format": 1,
        "author": "system",
    }))
    (pack / "palettes" / "combos.json").write_text(json.dumps({
        "name": "Combinations",
        "palettes": [
            {"colors": ["#112233", "#AABBCC"]},
            {"name": "Dusk", "colors": ["#1d2b53", "#7e2553", "#ff004d"], "color_names": ["Navy", "Plum", "Red"]},
            {"colors": ["#000000", "#ffffff", "#888888"]},
            {"colors": ["not a color", "#ffffff", "#888888"]},
            "not a palette",
        ],
    }))
    (pack / "palettes" / "broken.json").write_text("{ nope")
    return pack


@pytest.mark.asyncio
async def test_palette_library_loads_from_stimpacks(client, tmp_path, monkeypatch):
    from agent.v2 import stimpacks as stimpacks_mod
    from agent.v2.draw_sdk import StimmaDrawAPI
    from config import get_settings

    pack = _write_palette_pack(tmp_path / "dev-packs")
    monkeypatch.setattr(get_settings(), "dev_stimpacks_dir", str(tmp_path / "dev-packs"))
    monkeypatch.setattr(stimpacks_mod, "_track_dev_stimpacks_enabled", lambda dev_dir: None)

    resp = await client.get("/api/palettes/library", params={"colors": 3})
    assert resp.status_code == 200, resp.text
    assert resp.json()["palettes"] == [
        {
            "id": "test-palettes/combos/Dusk",
            "name": "Dusk",
            "colors": ["#1d2b53", "#7e2553", "#ff004d"],
            "color_names": ["Navy", "Plum", "Red"],
        },
        {"id": "test-palettes/combos/2", "name": "No. 3", "colors": ["#000000", "#ffffff", "#888888"]},
    ]
    every = (await client.get("/api/palettes/library")).json()["palettes"]
    assert {"id": "test-palettes/combos/0", "name": "No. 1", "colors": ["#112233", "#aabbcc"]} in every

    # Edits to a file are picked up.
    combos = pack / "palettes" / "combos.json"
    data = json.loads(combos.read_text())
    data["palettes"] = data["palettes"][:1]
    combos.write_text(json.dumps(data) + "\n")
    assert (await client.get("/api/palettes/library", params={"colors": 3})).json() == {"palettes": []}

    shutil.rmtree(pack / "palettes")
    _write_palette_pack(tmp_path / "again")
    shutil.copytree(tmp_path / "again" / "test-palettes" / "palettes", pack / "palettes")
    ideas = StimmaDrawAPI(sdk=None).palette_ideas(colors=3, count=8)
    assert sorted(p["name"] for p in ideas) == ["Dusk", "No. 3"]
    assert all("id" not in p for p in ideas)
    assert StimmaDrawAPI(sdk=None).palette_ideas(colors=4) == []
