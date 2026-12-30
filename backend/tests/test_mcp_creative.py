"""Creative workflows through the same Streamable HTTP endpoint as an assistant."""

import asyncio
import json
import uuid
from productions.tests.app_support import PROGRAM, make_clip, switch_on  # noqa: F401

from tests.test_mcp_server import (
    body, mcp_app, mcp_http, product_image_bytes, product_upload, rpc, wait_job,  # noqa: F401
)


async def call(client, tool, **args):
    result = await rpc(client, tool, args)
    assert not result.get("isError"), (tool, result)
    return body(result)


async def write(client, tool, **args):
    return await call(client, tool, request_key=uuid.uuid4().hex, **args)


async def save(client, **args):
    job = await wait_job(client, await write(client, "content_update", **args))
    assert job["state"] == "succeeded", job
    return job["result"]


async def test_project_scope_follows_upload_collection_chat_and_asset(mcp_http):
    project = await write(mcp_http, "projects_update", action="create", name="Campaign")
    ref = project["project_ref"]
    assert ref == project["id"]
    assert "root_path" not in project
    context = {"additional_instructions": "Use square crops.", "memory": "Preferred color is green."}
    await write(mcp_http, "projects_update", action="update", project_ref=ref, **context)
    detail = await call(mcp_http, "projects_get", action="detail", project_ref=ref)
    assert all(detail[k] == v for k, v in context.items())
    assert "agent_tool_config" not in detail
    workspace = await call(mcp_http, "workspace_get")
    response = await mcp_http.post(workspace["upload_url"], content=product_image_bytes("green"),
        headers={"X-Filename": "wide.png", "X-Stimma-Project-Ref": ref})
    assert response.status_code == 200, response.text
    uploaded = response.json()
    asset = uploaded["asset_ref"]
    assert uploaded["revision_ref"].startswith("revision:")
    page = await call(mcp_http, "assets_query", project_ref=ref)
    assert [row["asset_ref"] for row in page["items"]] == [asset]
    unfiled = await call(mcp_http, "assets_query", scope="unfiled")
    assert all(row["asset_ref"] != asset for row in unfiled["items"])
    projects = await call(mcp_http, "projects_get", action="for_asset", asset_ref=asset)
    assert [p["project_ref"] for p in projects["items"]] == [ref]
    assert "activity" in await call(mcp_http, "projects_get", action="activity")

    other = await product_upload(mcp_http, product_image_bytes("purple"))
    collection = await write(mcp_http, "collections_update", action="create", name="Finals")
    collection_ref = collection["collection_ref"]
    await write(mcp_http, "collections_update", action="add", collection_ref=collection_ref,
                asset_refs=[asset, other["asset_ref"]])
    await write(mcp_http, "collections_update", action="update", collection_ref=collection_ref, project_ref=ref)
    detail = await call(mcp_http, "collections_get", action="detail", collection_ref=collection_ref)
    assert detail["project_ref"] == ref
    assert detail["sections"][0]["section_ref"].startswith("section:")
    assert {item["id"] for item in detail["sections"][0]["items"]} == {asset, other["asset_ref"]}
    membership = await call(mcp_http, "collections_get", action="for_asset", asset_ref=asset)
    assert [c["collection_ref"] for c in membership["items"]] == [collection_ref]
    assert (await call(mcp_http, "projects_get", action="detail", project_ref=ref))["asset_count"] == 2
    await write(mcp_http, "assets_update", action="remove_many_from_project", project_ref=ref,
                asset_refs=[asset, other["asset_ref"]])
    assert (await call(mcp_http, "assets_query", project_ref=ref))["total"] == 0

    await save(mcp_http, format="markdown", text="# Brief", project_ref=ref)
    chats = await call(mcp_http, "chats_get", action="list", project_ref=ref)
    chat_ref = chats["items"][0]["chat_ref"]
    await write(mcp_http, "chats_update", action="update", chat_ref=chat_ref, project_ref=None)
    assert (await call(mcp_http, "chats_get", action="list", project_ref=ref))["total"] == 0
    top = await call(mcp_http, "chats_get", action="list", scope="unfiled")
    assert any(c["chat_ref"] == chat_ref for c in top["items"])
    await write(mcp_http, "chats_update", action="trash", chat_ref=chat_ref)
    await write(mcp_http, "chats_update", action="restore", chat_ref=chat_ref)
    detail = await call(mcp_http, "chats_get", action="detail", chat_ref=chat_ref)
    assert detail["chat_ref"] == chat_ref and detail["project_ref"] is None


async def test_saved_view_filters_are_scoped_and_reusable(mcp_http):
    from database import MediaItem, SavedView
    from database_registry import get_database_registry
    from implicit_markers import IMAGE_EDITOR_TOOL_ID
    from mcp_server.access import access

    caller = await access.authenticate("default", "test-credential-one")
    project = (await write(mcp_http, "projects_update", action="create", name="Stories"))["project_ref"]
    source = await product_upload(mcp_http, product_image_bytes("green"))
    edited = await save(mcp_http, format="image", transforms=[{"action": "flip_vertical"}],
                        source_ref=source["asset_ref"], project_ref=project)
    async with get_database_registry().get_database("default").async_session_maker() as session:
        # The edited marker is reserved for saves by the desktop image editor.
        media = await session.get(MediaItem, int(access.resolve(caller, edited["media_ref"], "media")))
        media.tool_id = IMAGE_EDITOR_TOOL_ID
        session.add(SavedView(name="Edited", project_id=int(access.resolve(caller, project, "project")),
                              filters=json.dumps({"mediaTypes": ["images"], "selectedMarkers": ["implicit:edited"],
                                                  "selectedProjects": [999], "projectMembership": "none"})))
        session.add(SavedView(name="Sources", filters=json.dumps({"selectedFolders": ["/private/example"],
                            "excludedFolders": ["/private/other"], "selectedTags": [123], "madeWith": [234],
                            "similarTo": [int(access.resolve(caller, source["media_ref"], "media"))],
                            "includeProjects": False})))
        session.add(SavedView(name="Before project filtering", filters="{}"))
        await session.commit()
    markers = await call(mcp_http, "catalog_get", kind="implicit_markers", project_ref=project)
    marker = next(m["marker_ref"] for m in markers["items"] if m["key"] == "edited")
    scoped = await call(mcp_http, "catalog_get", kind="saved_views", project_ref=project)
    assert len(scoped["items"]) == 1
    args = scoped["items"][0]["filters"]
    assert args["project_ref"] == project and args["marker_refs"] == [marker]
    assert [a["asset_ref"] for a in (await call(mcp_http, "assets_query", **args))["items"]] == [edited["asset_ref"]]
    views = await call(mcp_http, "catalog_get", kind="saved_views")
    assert "/private/" not in json.dumps(views)
    legacy = next(v["filters"] for v in views["items"] if v["name"] == "Before project filtering")
    results = (await call(mcp_http, "assets_query", **legacy))["items"]
    assert {edited["asset_ref"], source["asset_ref"]} <= {v["asset_ref"] for v in results}
    top = next(v["filters"] for v in views["items"] if v["name"] == "Sources")
    assert top["scope"] == "unfiled" and top["similar_to"] == [source["media_ref"]]
    assert top["tag_refs"][0].startswith("tag:") and top["element_refs"][0].startswith("asset:")
    assert top["source_refs"][0].startswith("source:") and top["excluded_source_refs"][0].startswith("source:")
    result = await rpc(mcp_http, "assets_update", {"action": "markers", "asset_refs": [edited["asset_ref"]],
                        "marker_ref": marker, "add": False, "request_key": uuid.uuid4().hex})
    assert result["isError"] and "read-only" in body(result)["message"]


async def test_deleted_or_invalid_project_is_rejected_before_writes(mcp_http):
    from database import Project
    from database_registry import get_database_registry
    from datetime import datetime

    ref = (await write(mcp_http, "projects_update", action="create", name="Retired"))["id"]
    async with get_database_registry().get_database("default").async_session_maker() as session:
        from sqlalchemy import select
        project = await session.scalar(select(Project).where(Project.name == "Retired"))
        project.deleted_at = datetime.utcnow()
        await session.commit()
    before = (await call(mcp_http, "assets_query"))["total"]
    url = (await call(mcp_http, "workspace_get"))["upload_url"]
    for bad in (ref, "123"):
        result = await rpc(mcp_http, "content_update", {"format": "markdown", "text": "gone",
            "project_ref": bad, "request_key": uuid.uuid4().hex})
        assert result["isError"] and body(result)["code"] == "not_found"
        response = await mcp_http.post(url, content=product_image_bytes("red"),
            headers={"X-Filename": "never.png", "X-Stimma-Project-Ref": bad})
        assert response.status_code == 403 and response.json()["error"] == "not_found"
    assert (await call(mcp_http, "assets_query"))["total"] == before


async def test_similarity_queries_resolve_exact_media_and_sign_the_result(mcp_http, monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    from clip_service import CLIP_EMBEDDING_DIM
    from database import Face, MediaItem
    from database_registry import get_database_registry
    from mcp_server.access import access

    monkeypatch.setattr("clip_service.get_clip_service", lambda: SimpleNamespace(compute_similarity=np.dot))
    caller = await access.authenticate("default", "test-credential-one")
    images = [await product_upload(mcp_http, product_image_bytes(c)) for c in ("navy", "blue", "yellow")]
    async with get_database_registry().get_database("default").async_session_maker() as session:
        for i, image in enumerate(images):
            mid = int(access.resolve(caller, image["media_ref"], "media"))
            vector = np.zeros(CLIP_EMBEDDING_DIM, dtype=np.float32)
            vector[i // 2] = 1
            media = await session.get(MediaItem, mid)
            media.set_embedding(vector)
            face = Face(media_id=mid, bbox_x=0, bbox_y=0, bbox_width=1, bbox_height=1, confidence=1)
            face.set_embedding(vector[:512])
            session.add(face)
        await session.commit()
    for args in ({"similar_to": images[0]["asset_ref"]}, {"similar_face_to": [images[0]["revision_ref"]]}):
        matches = await call(mcp_http, "assets_query", media_types="image", similarity_threshold=0.9, **args)
        assert matches["reference_refs"] == [images[0]["media_ref"]]
        assert {item["asset_ref"] for item in matches["items"]} == {item["asset_ref"] for item in images[:2]}
    raw = await rpc(mcp_http, "assets_query", {"similar_to": "1"})
    assert raw["isError"] and body(raw)["code"] == "not_found"


async def test_media_pickers_and_nested_keyframes_are_pinned_before_dispatch(mcp_http, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from mcp_server import jobs, workspace
    from mcp_server.access import access
    from mcp_server.models import McpOperation
    from database_registry import get_database_registry

    image = await product_upload(mcp_http, product_image_bytes("blue"))
    clip = await product_upload(mcp_http, make_clip(tmp_path / "clip.mp4").read_bytes(), "clip.mp4")
    caller = await access.authenticate("default", "test-credential-one")
    descriptor = SimpleNamespace(
        parameter_schema={"type": "object", "properties": {
            "clips": {"type": "array", "items": {"type": "string"}, "x-control": "video_picker"},
            "track": {"type": "string", "x-control": "audio_picker"},
            "inputs": {"type": "array", "items": {"type": "string", "x-media": "image"}},
            "mask": {"type": "string", "x-control": "mask_editor"},
            "frame": {"type": "string", "x-control": "video_frame_picker"},
            "keyframes": {"type": "array", "items": {"type": "object", "properties": {
                "media": {"type": "string", "x-media": ["image", "video"], "x-accept-media": ["image/png"]},
            }}},
        }}, output_schema={}, metadata={},
    )
    async def descriptor_for(*args):
        return "test:pin", None, descriptor

    monkeypatch.setattr(workspace, "tool_descriptor", descriptor_for)
    monkeypatch.setattr(jobs, "spawn", lambda *args: None)
    ref = image["asset_ref"]
    # Audio pickers also accept videos to use their soundtrack.
    params = {"clips": [clip["asset_ref"]], "track": clip["revision_ref"], "mask": ref,
              "frame": ref, "keyframes": [{"media": ref}]}
    args = {"tool_ref": access.ref(caller, "tool", "test:pin"),
            "schema_version": workspace.tool_version(descriptor), "parameters": params,
            "chain": [{"tool_ref": access.ref(caller, "tool", "test:pin"),
                       "schema_version": workspace.tool_version(descriptor),
                       "parameters": {"mask": ref}, "input_from_previous": "inputs"}]}
    accepted = await write(mcp_http, "tools_run", **args)
    async with get_database_registry().get_database("default").async_session_maker() as session:
        job = await session.get(McpOperation, access.resolve(caller, accepted["job_ref"], "job"))
        pinned = json.loads(job.input_json)
        assert ref not in job.input_json
        assert pinned["chain"][0]["parameters"]["mask"] == image["media_ref"]
        resolved = await workspace.tool_parameters(caller, descriptor, pinned["parameters"], session)
        mid = int(access.resolve(caller, image["media_ref"], "media"))
        vid = int(access.resolve(caller, clip["media_ref"], "media"))
        assert resolved == {"clips": [vid], "track": str(vid), "mask": str(mid), "frame": str(mid),
                            "keyframes": [{"media": mid}]}
    for bad in ({"input_from_previous": "other"}, {"parameters": {"mask": "some-file.png"}}):
        result = await rpc(mcp_http, "tools_run", {**args, "request_key": uuid.uuid4().hex,
            "chain": [{**args["chain"][0], **bad}]})
        assert result["isError"]


async def test_video_setting_and_clip_assembly_are_independent(mcp_http, tmp_path):
    import base64
    import io
    from PIL import Image

    assert (await call(mcp_http, "workspace_get"))["productions_enabled"] is False
    formats = (await call(mcp_http, "catalog_get", kind="formats"))["content_update"]
    assert "video" not in formats and {"join_video", "element", "sheet", "print"} <= set(formats)
    disabled = await rpc(mcp_http, "content_update", {"format": "video", "program": PROGRAM,
                                                      "request_key": uuid.uuid4().hex})
    assert disabled["isError"] and body(disabled)["code"] == "feature_disabled"
    first = await product_upload(mcp_http, make_clip(tmp_path / "red.mp4").read_bytes(), "first.mp4")
    last = await product_upload(mcp_http, make_clip(tmp_path / "last.mp4", color="green").read_bytes(), "last.mp4")
    value = await save(mcp_http, format="join_video", segments=[
        {"ref": first["asset_ref"], "trim_tail": 4},
        {"ref": last["revision_ref"], "trim_head": 6, "overlap": 2},
    ])
    assert value["frames"] == 84 and value["fps"] == 24
    preview = await rpc(mcp_http, "media_read", {"ref": value["media_ref"]})
    assert not preview.get("isError"), preview
    image = Image.open(io.BytesIO(base64.b64decode(preview["content"][0]["data"])))
    assert image.width <= 1024 and image.width > image.height
    assert image.getpixel((10, 10))[0] > 200
    assert image.getpixel((image.width - 10, 10))[1] > 90


def unheard(timeline):
    """A rendered timeline also says how it sounds; a check does not."""
    sound = ("sound", "levels", "lines")
    plain = {k: v for k, v in timeline.items() if k not in sound}
    return {**plain, "items": [{k: v for k, v in item.items() if k not in sound} for item in plain["items"]]}


async def test_production_check_render_edit_and_restore(mcp_http, tmp_path, switch_on, monkeypatch):
    from database_registry import get_database_registry
    from mcp_server.access import access
    from productions import bundle

    assert (await call(mcp_http, "workspace_get"))["productions_enabled"] is True
    assert "video" in (await call(mcp_http, "catalog_get", kind="formats"))["content_update"]
    info = await call(mcp_http, "content_get", action="video_help")
    assert "@production" in info["program_api"]
    first = await product_upload(mcp_http, make_clip(tmp_path / "red.mp4").read_bytes(), "a.mp4")
    second = await product_upload(mcp_http, make_clip(tmp_path / "blue.mp4", color="blue").read_bytes(), "b.mp4")
    slots = {"a": [{"ref": first["asset_ref"], "label": "Day", "marks": {"hit": 0.5}}],
             "b": [{"ref": second["media_ref"]}]}
    bad = await rpc(mcp_http, "content_get", {"action": "video_check", "program": PROGRAM})
    assert bad["isError"] and body(bad)["code"] == "video_program_error" and "slot" in body(bad)["message"]
    invalid = await rpc(mcp_http, "content_update", {"format": "video", "program": PROGRAM,
        "slots": {"a": [{"ref": "12"}]}, "request_key": uuid.uuid4().hex})
    assert invalid["isError"] and body(invalid)["code"] == "not_found"
    checked = await call(mcp_http, "content_get", action="video_check", program=PROGRAM, slots=slots)
    assert checked["timeline"]["slots"]["a"]["chosen"] == "t1"
    assert checked["timeline"]["duration"] == 3.25
    project = (await write(mcp_http, "projects_update", action="create", name="Video"))["project_ref"]
    original = await save(mcp_http, format="video", program=PROGRAM, slots=slots, title="Film", project_ref=project)
    assert unheard(original["timeline"]) == checked["timeline"]
    assert (await call(mcp_http, "assets_query", project_ref=project))["total"] == 1
    download = await call(mcp_http, "media_export", ref=original["media_ref"])
    assert (await mcp_http.get(download["download_url"])).content[4:8] == b"ftyp"
    detail = await call(mcp_http, "content_get", ref=original["asset_ref"])
    assert detail["program"] == PROGRAM and detail["draft"] is None
    row = (await call(mcp_http, "assets_get", refs=[original["asset_ref"]]))["items"][0]
    assert row["asset"]["current_revision_ref"] == row["revision"]["revision_ref"] == original["revision_ref"]
    assert row["media"]["media_ref"] == original["media_ref"]
    assert "file_path" not in json.dumps(row) and "media_id" not in json.dumps(row)
    assert detail["slots"]["a"][0]["ref"] == first["media_ref"]
    assert detail["slots"]["a"][0]["marks"] == {"hit": 0.5}
    assert "media_id" not in json.dumps(detail)
    caller = await access.authenticate("default", "test-credential-one")
    asset_id = int(access.resolve(caller, original["asset_ref"], "asset"))
    async with get_database_registry().get_database("default").async_session_maker() as session:
        await bundle.put_draft(session, asset_id, {"params": {"pace": 1.5}, "overrides": {"cap-b": {"text": "Evening"}}})
        await session.commit()
    current = await call(mcp_http, "content_get", ref=original["asset_ref"])
    assert current["draft"]["params"] == {"pace": 1.5}
    guard = dict(target_asset_ref=original["asset_ref"], expected_current_revision=original["revision_ref"])
    edit = dict(slots={"a": [{"ref": second["media_ref"], "label": "Night"}]}, choose={"a": -1},
                edits={"params": {"pace": 2.0}, "order": ["intro", "b", "a"], "overrides": {
                    "a": {"trim_take": "t2", "in_delta": 0.25, "speed": 1.25, "mute": True},
                    "title": {"text": "Night"},
                }})
    predicted = await call(mcp_http, "content_get", action="video_check", source_ref=original["asset_ref"], **edit)
    updated = await save(mcp_http, format="video", **guard, **edit)
    assert unheard(updated["timeline"]) == predicted["timeline"]
    assert updated["timeline"]["slots"]["a"]["chosen"] == "t2"
    assert updated["timeline"]["hand_order"] == ["intro", "b", "a"]
    now = await call(mcp_http, "content_get", ref=updated["asset_ref"])
    assert now["edits"]["params"]["pace"] == 2.0 and now["draft"] is None
    assert now["timeline"] == predicted["timeline"]
    assert now["edits"]["overrides"] == {**edit["edits"]["overrides"], "cap-b": {"text": "Evening"}}
    stale = await wait_job(mcp_http, await write(mcp_http, "content_update", format="video", **guard, **edit))
    assert stale["result"]["code"] == "revision_conflict"
    restored = await save(mcp_http, format="restore", revision_ref=original["revision_ref"],
                          target_asset_ref=original["asset_ref"], expected_current_revision=updated["revision_ref"])
    again = await call(mcp_http, "content_get", ref=restored["asset_ref"])
    assert again["program"] == PROGRAM and again["slots"] == detail["slots"]
    assert again["edits"] == detail["edits"]
    assert again["draft"] is None

    # A desktop change made while the renderer runs belongs to the next edit.
    from productions import render

    async def change_draft(pace):
        async with get_database_registry().get_database("default").async_session_maker() as session:
            await bundle.put_draft(session, asset_id, {"params": {"pace": pace}})
            await session.commit()

    original_render = render.render_timeline
    async def editing_during_render(*args, **kwargs):
        await change_draft(1.75)
        return await original_render(*args, **kwargs)

    await change_draft(1.25)
    monkeypatch.setattr(render, "render_timeline", editing_during_render)
    await save(mcp_http, format="video", target_asset_ref=original["asset_ref"],
               expected_current_revision=restored["revision_ref"])
    now = await call(mcp_http, "content_get", ref=original["asset_ref"])
    assert now["edits"]["params"]["pace"] == 1.25
    assert now["draft"]["params"]["pace"] == 1.75


async def test_element_menu_revisions_project_discovery_and_outputs(mcp_http):
    from database_registry import get_database_registry
    from elements.lineage import record_media_elements
    from mcp_server.access import access

    project = (await write(mcp_http, "projects_update", action="create", name="Campaign elements"))["project_ref"]
    face = await product_upload(mcp_http, product_image_bytes("orange"))
    drawing = await product_upload(mcp_http, product_image_bytes("gray"))
    element = await save(mcp_http, format="element", title="Mira", kind="character", tags=["portrait"],
        project_ref=project, instructions="Keep the blue jacket.",
        media_menu=[{"key": "face", "ref": face["asset_ref"]},
                    {"key": "sketch", "ref": drawing["revision_ref"], "status": "candidate"}],
        files=[{"name": "files/style.txt", "text": "Watercolors"}])
    found = await call(mcp_http, "catalog_get", kind="elements", project_ref=project, query="portrait")
    assert [e["asset_ref"] for e in found["items"]] == [element["asset_ref"]]
    detail = await call(mcp_http, "content_get", ref=element["revision_ref"])
    assert detail["instructions"] == "Keep the blue jacket."
    assert detail["media"][0]["ref"] == face["asset_ref"]
    assert detail["media"][1]["ref"] == drawing["media_ref"]
    assert detail["cover_member_key"] == "face" and detail["files"][0]["name"] == "style.txt"
    assert "asset_id" not in json.dumps(detail) and "media_id" not in json.dumps(detail)
    guard = dict(target_asset_ref=element["asset_ref"], expected_current_revision=element["revision_ref"])
    updated = await save(mcp_http, format="element", **guard, cover_member_key="sketch",
                         instructions="Keep the yellow jacket.")
    after = await call(mcp_http, "content_get", ref=updated["asset_ref"])
    assert after["cover_member_key"] == "sketch" and after["files"] == detail["files"]
    assert after["instructions"] == "Keep the yellow jacket."
    old = await call(mcp_http, "content_get", ref=element["media_ref"])
    assert old["instructions"] == detail["instructions"]
    bad = await wait_job(mcp_http, await write(mcp_http, "content_update", format="element", **guard))
    assert bad["result"]["code"] == "revision_conflict"
    caller = await access.authenticate("default", "test-credential-one")
    async with get_database_registry().get_database("default").async_session_maker() as session:
        await record_media_elements(session, int(access.resolve(caller, drawing["media_ref"], "media")),
            [{"asset_id": int(access.resolve(caller, element["asset_ref"], "asset"))}])
        await session.commit()
    used = await call(mcp_http, "content_get", ref=drawing["media_ref"])
    assert used["made_with"][0]["asset_ref"] == element["asset_ref"]
    outputs = (await call(mcp_http, "content_get", ref=element["asset_ref"]))["outputs"]
    assert [item["asset_ref"] for item in outputs["items"]] == [drawing["asset_ref"]]
    page = await call(mcp_http, "assets_query", element_refs=[element["asset_ref"]])
    assert [item["asset_ref"] for item in page["items"]] == [drawing["asset_ref"]]
    restored = await save(mcp_http, format="restore", target_asset_ref=element["asset_ref"],
        revision_ref=element["revision_ref"], expected_current_revision=updated["revision_ref"])
    menu = (await call(mcp_http, "content_get", ref=restored["asset_ref"]))["media"]
    assert [e["ref"] for e in menu] == [face["asset_ref"], drawing["media_ref"]]


async def test_sheet_roundtrip_retains_review_and_signs_kit_attributes(mcp_http):
    from contact_sheet import add_comment, set_answer
    from database_registry import get_database_registry
    from mcp_server.access import access

    a = await product_upload(mcp_http, product_image_bytes("red"))
    b = await product_upload(mcp_http, product_image_bytes("green"))
    html = (f'<stimma-media id="hero" ref="{a["asset_ref"]}" />'
            '<stimma-field id="media_id">Notes</stimma-field><stimma-field id="camera_path">Angle</stimma-field>'
            f'<stimma-compare id="pair" a="{a["media_ref"]}" b="{b["revision_ref"]}" />'
            f'<stimma-choice id="color"><stimma-option value="b" ref="{b["asset_ref"]}">Green</stimma-option></stimma-choice>')
    sheet = await save(mcp_http, format="sheet", html=html, title="Choices")
    caller = await access.authenticate("default", "test-credential-one")
    async with get_database_registry().get_database("default").async_session_maker() as session:
        asset_id = int(access.resolve(caller, sheet["asset_ref"], "asset"))
        await add_comment(session, asset_id, "hero", "More contrast")
        await set_answer(session, asset_id, "color", "b")
        await set_answer(session, asset_id, "media_id", "Third")
        await set_answer(session, asset_id, "camera_path", "Wide")
        await session.commit()
    detail = await call(mcp_http, "content_get", ref=sheet["asset_ref"])
    assert detail["html"].count(a["media_ref"]) == 2 and detail["html"].count(b["media_ref"]) == 2
    assert detail["review"]["answers"]["color"]["value"] == "b"
    assert detail["review"]["comments"][0]["value"] == "More contrast"
    assert detail["review"]["answers"]["media_id"]["value"] == "Third"
    assert detail["review"]["answers"]["camera_path"]["value"] == "Wide"
    assert detail["review"]["pending"] == 4
    revision = await save(mcp_http, format="sheet", html="<h1>New choices</h1>" + detail["html"],
        target_asset_ref=sheet["asset_ref"], expected_current_revision=sheet["revision_ref"])
    after = await call(mcp_http, "content_get", ref=revision["asset_ref"])
    assert after["review"] == detail["review"] and after["components"] == detail["components"]
    invalid = await rpc(mcp_http, "content_update", {"format": "sheet", "html": '<stimma-media ref="media:1" />',
                                                     "request_key": uuid.uuid4().hex})
    assert invalid["isError"] and body(invalid)["code"] == "not_found"


async def test_print_authorship_signed_controls_rerender_and_press_export(mcp_http):
    from PIL import Image
    import io
    from tests.test_print_shop import _boxes, _raster

    photo = await product_upload(mcp_http, product_image_bytes("red"))
    other = await product_upload(mcp_http, product_image_bytes("blue"))
    source = '''import doodla as dd

@dd.program(size=("2in", "1in"))
def poster(p, photo: dd.Image, accent: dd.Color = "#00cc00"):
    p.background(accent)
    p.image(photo, 0, 0, p.width * 0.5, p.height, fit=dd.COVER)
'''
    info = await call(mcp_http, "content_get", action="print_help")
    assert "@dd.program" in info["example"]["program"]
    initial = await save(mcp_http, format="print", program=source, title="Postcard", dpi=100,
                         props={"photo": {"ref": photo["asset_ref"]}}, palettes=[{"name": "Warm", "colors": {"accent": "#ffee00"}}])
    assert (initial["width"], initial["height"]) == (200, 100)
    detail = await call(mcp_http, "content_get", ref=initial["asset_ref"])
    assert detail["program"] == source and detail["props_schema"]["photo"]["type"] == "media"
    assert detail["props"]["photo"] == {"ref": photo["media_ref"]}
    assert "media_id" not in json.dumps(detail)
    revised = await save(mcp_http, format="print", target_asset_ref=initial["asset_ref"],
        expected_current_revision=initial["revision_ref"], props={"photo": {"ref": other["media_ref"]}, "accent": "#ffff00"})
    current = await call(mcp_http, "content_get", ref=revised["asset_ref"])
    assert current["props"]["photo"] == {"ref": other["media_ref"]} and current["palettes"] == detail["palettes"]
    png = await call(mcp_http, "media_export", ref=revised["media_ref"])
    image = Image.open(io.BytesIO((await mcp_http.get(png["download_url"])).content)).convert("RGB")
    assert image.getpixel((50, 50))[2] > 200 and image.getpixel((150, 50)) == (255, 255, 0)
    pdf = await save(mcp_http, format="export", source_ref=revised["media_ref"], output_format="print-pdf",
                     bleed=0.125, crop_marks=True, dpi=600)
    data = (await mcp_http.get(pdf["download_url"])).content
    assert _boxes(data)["trim"] == (36.0, 36.0, 180.0, 108.0)
    assert _boxes(data)["bleed"] == (27.0, 27.0, 189.0, 117.0)
    pixels = _raster(data, dpi=72)
    assert pixels[72, 72, 2] > 200 and pixels[72, 144, 2] < 10
    assert "asset_ref" not in pdf
    raw = await rpc(mcp_http, "content_update", {"format": "print", "program": source,
        "props": {"photo": {"media_id": 1}}, "request_key": uuid.uuid4().hex})
    assert raw["isError"] and body(raw)["code"] == "invalid_arguments"
    invalid = await wait_job(mcp_http, await write(mcp_http, "content_update", format="print",
        source_ref=revised["media_ref"], props={"photo": 1}))
    assert invalid["result"]["code"] == "invalid_arguments"


async def test_agent_questions_use_current_runtime_and_turn_attachments(mcp_http, monkeypatch):
    import agent
    from agent_runtime import admission, chats
    from database import ChatItem
    from mcp_server import jobs
    from mcp_server.access import access

    red = await product_upload(mcp_http, product_image_bytes("red"))
    blue = await product_upload(mcp_http, product_image_bytes("blue"))
    caller = await access.authenticate("default", "test-credential-one")
    turns = []
    signaled = []

    async def ask(**kwargs):
        turns.append(kwargs["selected_media_ids"])
        if len(turns) == 1:
            session, chat = kwargs["session"], kwargs["chat"]
            session.add(ChatItem(chat_id=chat.id, item_type="hitl_request",
                                 item_metadata=json.dumps({"type": "ask_user", "closed": True})))
            await admission.record_pause(session, kwargs["ws_manager"], chat, kind="ask_user",
                tool_use_id="colors", name="ask_user", args={"content": "Here are two directions.", "questions": [
                    {"question": "What color?", "options": [{"label": "Red"}, {"label": "Blue"}]},
                    {"question": "Texture?", "options": [{"label": "Glossy"}, {"label": "Matte"}]},
                ]}, workspace_dir=None, generation=1)

    monkeypatch.setattr(agent, "run_agent", ask)
    monkeypatch.setattr(chats, "signal", lambda chat_id: signaled.append(chat_id))
    accepted = await write(mcp_http, "agent_start", brief="Draft", references=[{"ref": red["asset_ref"]}])
    pending = await wait_job(mcp_http, accepted)
    assert pending["state"] == "input_required", pending
    assert any(e["text"] == "Here are two directions." for e in pending["events"])
    request = dict(job_ref=pending["job_ref"], controller_version=pending["controller_version"],
                   interaction_ref=pending["interaction"]["interaction_ref"])
    for bad in ({"choice_indices": [0]}, {"approved": True}, {}, {"choice_indices": [1, 2]}):
        rejected = await rpc(mcp_http, "interaction_respond", {**request, "response": bad, "request_key": uuid.uuid4().hex})
        assert rejected["isError"] and body(rejected)["code"] == "invalid_arguments"
    answer = dict(**request, response={"choice_indices": [1, 0]}, request_key=uuid.uuid4().hex)
    answered = await call(mcp_http, "interaction_respond", **answer)
    finished = await wait_job(mcp_http, answered)
    assert finished["state"] == "succeeded" and len(signaled) == 1, finished
    response = next(e for e in finished["events"] if e["type"] == "hitl_response")
    assert response["metadata"]["answer"] == "What color?: Blue\nTexture?: Glossy"
    assert await call(mcp_http, "interaction_respond", **answer) == answered and len(signaled) == 1
    continued = await write(mcp_http, "agent_continue", job_ref=pending["job_ref"],
        controller_version=finished["controller_version"], message="Use this version.",
        references=[{"ref": blue["revision_ref"], "role": "palette"}])
    final = await wait_job(mcp_http, continued)
    assert final["state"] == "succeeded"
    assert turns == [[int(access.resolve(caller, ref, "media"))] for ref in (red["media_ref"], blue["media_ref"])]
    mcp_http.headers["Authorization"] = "Bearer test-credential-two"
    assert body(await rpc(mcp_http, "jobs_get", {"job_ref": pending["job_ref"]}))["code"] == "not_found"
    mcp_http.headers["Authorization"] = "Bearer test-credential-one"
    await jobs.takeover("default", signaled[0])
    taken = await call(mcp_http, "jobs_get", job_ref=pending["job_ref"])
    assert taken["state"] == "control_changed" and "events" not in taken


async def test_inprocess_permission_answer_resumes_once(mcp_http, monkeypatch):
    import agent
    from agent.v2.tool_permission_gate import await_call_approval
    from database_registry import get_database_registry

    decisions = []
    async def gated(**kwargs):
        decisions.append(await await_call_approval(
            chat_id=kwargs["chat"].id, name="call_tool", args={"tool_id": "test:example"},
            session_maker=get_database_registry().get_database("default").async_session_maker,
            stopped=lambda: False, limit_seconds=10,
        ))

    monkeypatch.setattr(agent, "run_agent", gated)
    accepted = await write(mcp_http, "agent_start", brief="Try this tool")
    async with asyncio.timeout(8):
        while True:
            pending = await call(mcp_http, "jobs_get", job_ref=accepted["job_ref"])
            if pending["state"] == "input_required":
                break
            assert pending["state"] in ("queued", "running"), pending
            await asyncio.sleep(0.02)
    assert "_inprocess_request_id" not in json.dumps(pending)
    request = dict(job_ref=pending["job_ref"], controller_version=pending["controller_version"],
                   interaction_ref=pending["interaction"]["interaction_ref"], request_key=uuid.uuid4().hex)
    bad = await rpc(mcp_http, "interaction_respond", {**request, "response": {"approved": True, "scope": "always"}})
    assert bad["isError"] and body(bad)["code"] == "invalid_arguments"
    answer = {**request, "response": {"approved": False}}
    submitted = await call(mcp_http, "interaction_respond", **answer)
    assert await call(mcp_http, "interaction_respond", **answer) == submitted
    finished = await wait_job(mcp_http, submitted)
    assert finished["state"] == "succeeded" and "interaction" not in finished
    assert decisions == [{"approved": False, "scope": "once"}]
    assert len([event for event in finished["events"] if event["type"] == "hitl_response"]) == 1


async def test_project_tool_discovery_honors_overrides(mcp_http, monkeypatch):
    from types import SimpleNamespace
    from database import Project
    from database_registry import get_database_registry
    from mcp_server.access import access
    from providers.registry import ProviderRegistry

    project = await write(mcp_http, "projects_update", action="create", name="Restricted")
    ref = project["project_ref"]
    caller = await access.authenticate("default", "test-credential-one")
    async with get_database_registry().get_database("default").async_session_maker() as session:
        row = await session.get(Project, int(access.resolve(caller, ref, "project")))
        row.agent_tool_config = json.dumps({"denied_tools": ["test:animate"]})
        await session.commit()
    descriptor = SimpleNamespace(name="Animate", description="", task_types=["image-to-video"])
    provider = SimpleNamespace(provider_name="Example", status=SimpleNamespace(value="available"))
    monkeypatch.setattr(ProviderRegistry, "list_all_tools", lambda self: [("test:animate", provider, descriptor)])
    assert (await call(mcp_http, "tools_search", query="test:animate"))["total"] == 1
    assert (await call(mcp_http, "tools_search", project_ref=ref))["total"] == 0


async def test_transcript_of_a_clip(mcp_http, monkeypatch, tmp_path):
    import speech.listen
    from speech.listen import Speech, Word

    monkeypatch.setattr(speech.listen, "get_listener",
                        lambda: lambda path, *, text=None: Speech("words", [Word("Hello.", 0.4, 0.9)]))
    workspace = await call(mcp_http, "workspace_get")
    response = await mcp_http.post(workspace["upload_url"], content=make_clip(tmp_path / "said.mp4").read_bytes(),
                                   headers={"X-Filename": "said.mp4"})
    said = await call(mcp_http, "content_get", action="transcript", ref=response.json()["asset_ref"])
    assert said["state"] == "words" and said["words"][0]["text"] == "Hello." and said["media_ref"].startswith("media:")
    picture = await product_upload(mcp_http, product_image_bytes("teal"))
    assert (await call(mcp_http, "content_get", action="transcript", ref=picture["asset_ref"]))["state"] == "none"
