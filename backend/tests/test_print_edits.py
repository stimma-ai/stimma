"""Edited prints: the image editor's stack over a print base, kept re-renderable."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from PIL import Image
from sqlalchemy import select

import image_stack_service as stack
from database import Asset, AssetRevision, MediaItem, MediaOwner
from scalable_image_bundle import SCALABLE_EDITS_FORMAT, load_print_edits
from tests.test_scalable_controls import _make_scalable


@pytest.fixture(autouse=True)
def _forget_cached_sources():
    """Media ids restart with each test module's database; a cached source must not outlive it."""
    yield
    from routes import scalable_images

    scalable_images._source_cache.clear()


def _png_bytes(size, color=(10, 200, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _document(base, edits=None):
    return {
        "format": stack.DOCUMENT_FORMAT,
        "version": stack.DOCUMENT_VERSION,
        "base": base,
        "canvas": {"width": base["width"], "height": base["height"]},
        "edits": edits if edits is not None else [
            {"id": "adj1", "class": "parametric", "enabled": True, "label": "Adjust",
             "exec": {"kind": "adjust"}, "params": {"exposure": 0.5}},
        ],
    }


async def _edited_print(client, db_session, tmp_path, name):
    """A print opened in the editor and saved with one edit, as the editor saves."""
    media_id, asset_id = await _make_scalable(db_session, tmp_path, name)
    opened = (await client.post("/api/image-stack/open", json={"asset_id": asset_id})).json()
    base = opened["base"]
    document = _document(base)
    written = await client.put(f"/api/image-stack/{opened['document_id']}/document", json={"document": document})
    assert written.status_code == 200, written.text
    response = await client.post(
        "/api/media/save-edit",
        files={"file": ("edited.png", _png_bytes((base["width"], base["height"])), "image/png")},
        data={
            "source_media_id": str(media_id),
            "asset_id": str(asset_id),
            "base_revision_id": str(base["revision_id"]),
            "working_document_id": str(opened["document_id"]),
            "stack_document": json.dumps(document),
            "autosave": "true",
        },
    )
    assert response.status_code == 200, response.text
    return {
        "print_media_id": media_id,
        "asset_id": asset_id,
        "document_id": opened["document_id"],
        "base": base,
        "document": document,
        "edited": response.json(),
    }


@pytest.mark.asyncio
async def test_saving_edits_over_a_print_keeps_the_print_reachable(client, db_session, tmp_path):
    made = await _edited_print(client, db_session, tmp_path, "keep")
    edited_media_id = made["edited"]["media_id"]

    item = (await client.get(f"/api/media/{edited_media_id}")).json()
    sidecar = next(s for s in item.get("sidecars") or [] if s.get("format") == SCALABLE_EDITS_FORMAT)
    # The Controls summary rides along, never the program.
    assert sidecar["print_media_id"] == made["print_media_id"]
    assert "ground" in sidecar["props_schema"]
    assert "program_source" not in json.dumps(sidecar)

    body = (await client.get(f"/api/media/{edited_media_id}/print-edits")).json()
    assert body["print_media_id"] == made["print_media_id"]
    assert body["working_document_id"] == made["document_id"]
    assert body["document"]["edits"][0]["id"] == "adj1"

    # The base is pinned by the edited version.
    async with db_session() as session:
        pins = (await session.scalars(select(MediaOwner).where(
            MediaOwner.media_id == made["print_media_id"],
            MediaOwner.root_kind == "scalable_image_media",
            MediaOwner.root_id == str(edited_media_id),
            MediaOwner.deleted_at.is_(None),
        ))).all()
        assert [p.role for p in pins] == ["print_base"]

    # The preview of an edited print draws its base: the app replays the edits.
    preview = await client.post(
        f"/api/media/{edited_media_id}/scalable-preview",
        json={"props": {"ground": "#ff0000"}, "long_edge": 150},
    )
    assert preview.status_code == 200, preview.text
    pixel = Image.open(io.BytesIO(preview.content)).convert("RGB").getpixel((140, 10))
    assert pixel[0] > 200 and pixel[2] < 60


@pytest.mark.asyncio
async def test_edits_over_a_plain_image_record_nothing(client, db_session, tmp_path):
    from tests.test_image_stack import _asset

    asset_id, media_id, _ = await _asset(db_session, tmp_path, name="plain-edits")
    opened = (await client.post("/api/image-stack/open", json={"asset_id": asset_id})).json()
    response = await client.post(
        "/api/media/save-edit",
        files={"file": ("edited.png", _png_bytes((256, 128)), "image/png")},
        data={
            "source_media_id": str(media_id),
            "asset_id": str(asset_id),
            "base_revision_id": str(opened["base"]["revision_id"]),
            "working_document_id": str(opened["document_id"]),
            "stack_document": json.dumps(_document(opened["base"])),
        },
    )
    assert response.status_code == 200, response.text
    assert (await client.get(f"/api/media/{response.json()['media_id']}/print-edits")).status_code == 404


@pytest.mark.asyncio
async def test_a_control_change_rerenders_the_base_and_saves_the_replay(client, db_session, tmp_path):
    made = await _edited_print(client, db_session, tmp_path, "rerender")
    edited_media_id = made["edited"]["media_id"]

    base = await client.post(f"/api/media/{edited_media_id}/print-base", json={"props": {"ground": "#ff0000"}})
    assert base.status_code == 200, base.text
    new_base = base.json()
    assert (new_base["width"], new_base["height"]) == (made["base"]["width"], made["base"]["height"])

    async with db_session() as session:
        # A print in its own right, kept by the stack document, not a version.
        assert (await session.scalar(select(AssetRevision).where(
            AssetRevision.primary_media_id == new_base["media_id"]))) is None
        owner = await session.scalar(select(MediaOwner).where(
            MediaOwner.media_id == new_base["media_id"],
            MediaOwner.root_kind == "working_document",
            MediaOwner.root_id == str(made["document_id"]),
            MediaOwner.deleted_at.is_(None),
        ))
        assert owner is not None
        provisional = await session.scalar(select(MediaOwner).where(
            MediaOwner.media_id == new_base["media_id"], MediaOwner.root_kind == "upload",
            MediaOwner.deleted_at.is_(None),
        ))
        assert provisional is None
    base_item = (await client.get(f"/api/media/{new_base['media_id']}")).json()
    source = next(s for s in base_item["sidecars"] if s.get("format") == "scalable_image.source")
    assert [round(c) for c in source["props"]["ground"][:3]] == [255, 0, 0]

    saved = await client.post(
        f"/api/media/{edited_media_id}/print-edit-revision",
        files={"file": ("replay.png", _png_bytes((made["base"]["width"], made["base"]["height"]), (1, 2, 3)), "image/png")},
        data={"base_media_id": str(new_base["media_id"]), "note": "Ground changed"},
    )
    assert saved.status_code == 200, saved.text
    version = saved.json()
    assert version["note"] == "Ground changed"

    async with db_session() as session:
        asset = await session.get(Asset, made["asset_id"])
        assert asset.current_revision_id == version["revision_id"]
        edits = await load_print_edits(session, version["media_id"], "default")
        # The same stack, moved onto the new render; its coordinate space stays.
        assert edits.print_media_id == new_base["media_id"]
        assert edits.document["base"]["media_id"] == new_base["media_id"]
        assert edits.document["base"]["file_hash"] == new_base["file_hash"]
        assert edits.document["base"]["revision_id"] == made["base"]["revision_id"]
        assert edits.document["canvas"] == made["document"]["canvas"]
        assert edits.document["edits"] == made["document"]["edits"]

    # The editor, opened on that version, is told to move onto the new render.
    reopened = (await client.post("/api/image-stack/open", json={"asset_id": made["asset_id"]})).json()
    assert reopened["print_document"]["base"]["media_id"] == new_base["media_id"]

    # And its next autosave is this stack's own lineage, not "newer changes".
    moved = _document({**made["base"], "media_id": new_base["media_id"], "file_hash": new_base["file_hash"]})
    autosave = await client.post(
        "/api/media/save-edit",
        files={"file": ("edited.png", _png_bytes((made["base"]["width"], made["base"]["height"])), "image/png")},
        data={
            "source_media_id": str(new_base["media_id"]),
            "asset_id": str(made["asset_id"]),
            "base_revision_id": str(made["base"]["revision_id"]),
            "working_document_id": str(made["document_id"]),
            "stack_document": json.dumps(moved),
            "autosave": "true",
        },
    )
    assert autosave.status_code == 200, autosave.text
    async with db_session() as session:
        edits = await load_print_edits(session, autosave.json()["media_id"], "default")
        assert edits.print_media_id == new_base["media_id"]


@pytest.mark.asyncio
async def test_print_base_needs_a_document_for_a_plain_print(client, db_session, tmp_path):
    media_id, _ = await _make_scalable(db_session, tmp_path, "needs-doc")
    response = await client.post(f"/api/media/{media_id}/print-base", json={"props": {}})
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_export_of_an_edited_print_renders_only_the_base_when_asked(client, db_session, tmp_path):
    made = await _edited_print(client, db_session, tmp_path, "export")
    edited_media_id = made["edited"]["media_id"]
    refused = await client.post(f"/api/media/{edited_media_id}/scalable-export", json={"format": "png"})
    assert refused.status_code == 409
    # A print-shop render would drop the edits, so it is refused too.
    shop = await client.post(f"/api/media/{edited_media_id}/scalable-export", json={"format": "print-pdf"})
    assert shop.status_code == 409
    base = await client.post(
        f"/api/media/{edited_media_id}/scalable-export",
        json={"format": "png", "width": 600, "print_base": True},
    )
    assert base.status_code == 200, base.text
    assert Image.open(io.BytesIO(base.content)).size == (600, 400)


@pytest.mark.asyncio
async def test_replay_waits_for_a_window_and_takes_the_first_answer(monkeypatch):
    import print_replay

    sent = []

    async def broadcast(event, data, *args, **kwargs):
        sent.append((event, data))

    monkeypatch.setattr(print_replay, "_has_clients", lambda: True)
    monkeypatch.setattr(print_replay.ws_manager, "broadcast", broadcast)

    waiting = asyncio.create_task(print_replay.replay_in_app(edited_media_id=5, base_media_id=9, timeout=5))
    while not sent:
        await asyncio.sleep(0)
    event, data = sent[0]
    assert event == "print_replay_requested"
    assert (data["edited_media_id"], data["base_media_id"]) == (5, 9)
    assert print_replay.deliver(data["request_id"], b"\x89PNG one")
    assert not print_replay.deliver(data["request_id"], b"\x89PNG two")
    assert await waiting == b"\x89PNG one"


@pytest.mark.asyncio
async def test_replay_without_a_window_says_so(monkeypatch):
    import print_replay

    monkeypatch.setattr(print_replay, "_has_clients", lambda: False)
    with pytest.raises(print_replay.PrintReplayUnavailable, match="Stimma open"):
        await print_replay.replay_in_app(edited_media_id=5, base_media_id=9)


@pytest.mark.asyncio
async def test_failed_replay_stops_the_wait(monkeypatch):
    import print_replay

    sent = []

    async def broadcast(event, data, *args, **kwargs):
        sent.append(data)

    monkeypatch.setattr(print_replay, "_has_clients", lambda: True)
    monkeypatch.setattr(print_replay.ws_manager, "broadcast", broadcast)
    waiting = asyncio.create_task(print_replay.replay_in_app(edited_media_id=5, base_media_id=9, timeout=5))
    while not sent:
        await asyncio.sleep(0)
    assert print_replay.fail(sent[0]["request_id"], "No luck")
    with pytest.raises(print_replay.PrintReplayUnavailable, match="No luck"):
        await waiting


@pytest.mark.asyncio
async def test_the_stack_keeps_its_key_order(client, db_session, tmp_path):
    """The editor hashes its document as text, so the record keeps the order it was written in."""
    made = await _edited_print(client, db_session, tmp_path, "order")
    body = (await client.get(f"/api/media/{made['edited']['media_id']}/print-edits")).json()
    assert list(body["document"]) == list(made["document"])
    assert list(body["document"]["base"]) == list(made["document"]["base"])


@pytest.mark.asyncio
async def test_a_version_replays_the_paint_it_was_saved_with(client, db_session, tmp_path):
    """A Paint layer is rewritten in place as strokes land; a saved version keeps its own pixels."""
    media_id, asset_id = await _make_scalable(db_session, tmp_path, "paint-freeze")
    opened = (await client.post("/api/image-stack/open", json={"asset_id": asset_id})).json()
    doc_id, base = opened["document_id"], opened["base"]

    async def put_layer(color):
        r = await client.post(
            f"/api/image-stack/{doc_id}/payloads",
            files={"file": ("layer.png", _png_bytes((8, 8), color), "image/png")},
            data={"name": "op1-layer.png"},
        )
        assert r.status_code == 200, r.text
        return r.json()["ref"]

    ref = await put_layer((255, 0, 0))
    paint = {"id": "op1", "class": "container", "enabled": True, "label": "Paint",
             "exec": {"kind": "paint"}, "raster_ref": ref}
    document = _document(base, [paint])
    saved = await client.post(
        "/api/media/save-edit",
        files={"file": ("edited.png", _png_bytes((base["width"], base["height"])), "image/png")},
        data={
            "source_media_id": str(media_id), "asset_id": str(asset_id),
            "base_revision_id": str(base["revision_id"]), "working_document_id": str(doc_id),
            "stack_document": json.dumps(document),
        },
    )
    assert saved.status_code == 200, saved.text
    record = (await client.get(f"/api/media/{saved.json()['media_id']}/print-edits")).json()
    frozen = record["payloads"][ref]
    assert frozen != ref
    # The document itself is unchanged: the editor compares it to its own.
    assert record["document"]["edits"][0]["raster_ref"] == ref

    await put_layer((0, 0, 255))  # a later stroke rewrites the layer
    name = frozen.split("/", 1)[1]
    still = await client.get(f"/api/image-stack/{doc_id}/payloads/{name}")
    assert still.status_code == 200
    assert Image.open(io.BytesIO(still.content)).convert("RGB").getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.asyncio
async def test_a_changed_print_under_an_empty_stack_is_not_discarded(client, db_session, tmp_path):
    made = await _edited_print(client, db_session, tmp_path, "keep-base")
    new_base = (await client.post(
        f"/api/media/{made['edited']['media_id']}/print-base", json={"props": {"ground": "#00ff00"}},
    )).json()
    moved = _document({**made["base"], "media_id": new_base["media_id"], "file_hash": new_base["file_hash"]}, edits=[])
    assert (await client.put(f"/api/image-stack/{made['document_id']}/document", json={"document": moved})).status_code == 200
    response = await client.post("/api/media/discard-edit-autosave", json={
        "asset_id": made["asset_id"],
        "base_revision_id": made["base"]["revision_id"],
        "working_document_id": made["document_id"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["discarded"] is False
    assert response.json()["reason"] == "print_base"
