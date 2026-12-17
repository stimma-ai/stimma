import base64
import json

import pytest

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def test_edit_tree_and_history(client):
    key = (await client.post("/api/skills", json={})).json()["key"]

    async def read():
        response = await client.get("/api/skills/tree", params={"key": key})
        response.raise_for_status()
        return response.json()

    async def edit(action="edit", changes=None, expected=200, token=None):
        token = token or (await read())["version"]
        response = await client.post(
            "/api/skills/edit",
            json=dict(key=key, version=token, action=action, changes=changes or []),
        )
        assert response.status_code == expected, response.text

    start = await read()
    assert not start["undo"]
    data = base64.b64encode(b"\x00\xff").decode()
    await edit(
        changes=[
            dict(op="mkdir", path="art"),
            dict(op="add", path="art/photo.png", content=data),
        ]
    )
    added = await read()
    assert (
        await client.get(
            "/api/skills/file",
            params=dict(key=key, path="art/photo.png", version=added["version"]),
        )
    ).content == b"\x00\xff"
    for path in [
        "../file",
        "/etc/passwd",
        "C:\\temp",
        "stimpack.json",
        ".marketplace.json",
        "a/../x",
        "skills/new/SKILL.md",
    ]:
        await edit(changes=[dict(op="add", path=path, content=data)], expected=400)
    await edit(changes=[dict(op="move", path="art", dest="ref")])
    await edit(
        changes=[dict(op="remove", path="ref")], token=added["version"], expected=409
    )
    await edit("undo")
    assert (await read())["version"] == added["version"]
    await edit("redo")
    await edit(changes=[dict(op="remove", path="ref")])
    assert (await read())["version"] == start["version"]
    await edit("delete")
    assert (
        await client.get("/api/skills/tree", params={"key": key})
    ).status_code == 404


async def test_copy_and_switch(client, tmp_path, monkeypatch):
    from agent.v2 import stimpacks as sp

    pack = tmp_path / "press"
    skill = pack / "skills" / "press-test"
    (skill / "lib").mkdir(parents=True)
    (pack / "stimpack.json").write_text(json.dumps({"name": "press"}))
    (skill / "SKILL.md").write_text(
        "---\nname: press-test\nprovides: [ink]\n---\nProof"
    )
    (skill / "lib" / "ink.py").write_text("ink = 1")
    (skill / "lib" / "ink.py").chmod(0o755)
    monkeypatch.setattr(sp, "_dev_stimpacks_dir", lambda: tmp_path)
    original = "press/press-test"

    async def enabled():
        return [
            s["key"]
            for s in (await client.get("/api/skills")).json()
            if s["enabled"] and s["key"].endswith("/press-test")
        ]

    assert await enabled() == [original]
    response = await client.post("/api/skills", json={"source": original})
    key = response.json()["key"]
    assert await enabled() == [key]
    assert sp.find_skill(original, "default")[1].qualified_name == key
    copy = sp.find_skill(key, "default")[1].dir_path
    assert (copy / "lib" / "ink.py").read_text() == "ink = 1"
    import skill_workspace as ws

    tree = ws.scan(copy)
    token = ws.version(tree)
    cache = copy / "lib" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "ink.pyc").write_bytes(b"bytecode")
    assert ws.version(ws.scan(copy)) == token
    ws.change(tree, "move", "lib", "helpers")
    ws.commit("default", key, token, tree)
    assert (copy / "helpers" / "ink.py").stat().st_mode & 0o111 == (
        skill / "lib" / "ink.py"
    ).stat().st_mode & 0o111
    ws.commit("default", key, ws.version(ws.scan(copy)), {}, direction="past")
    assert ws.version(ws.scan(copy)) == token
    for target in (original, key):
        assert (
            await client.post(
                "/api/skills/edit", json=dict(key=target, version="", action="enable")
            )
        ).is_success
        assert await enabled() == [target]
    (copy / "link").symlink_to(pack)
    assert (
        await client.get("/api/skills/tree", params={"key": key})
    ).status_code == 400
    (copy / "link").unlink()


async def test_copy_tracks_original_and_delete_can_be_undone(
    client, tmp_path, monkeypatch
):
    from agent.v2 import stimpacks as sp

    pack = tmp_path / "redo"
    skill = pack / "skills" / "press-redo"
    skill.mkdir(parents=True)
    (pack / "stimpack.json").write_text(json.dumps({"name": "redo"}))
    (skill / "SKILL.md").write_text("---\nname: press-redo\n---\nProof")
    monkeypatch.setattr(sp, "_dev_stimpacks_dir", lambda: tmp_path)
    key = (
        await client.post("/api/skills", json={"source": "redo/press-redo"})
    ).json()["key"]

    async def mine():
        return next(
            (s for s in (await client.get("/api/skills")).json() if s["key"] == key),
            None,
        )

    async def edit(action, version=""):
        response = await client.post(
            "/api/skills/edit", json=dict(key=key, version=version, action=action)
        )
        response.raise_for_status()
        return response.json()

    copy = await mine()
    assert not copy["original_updated"] and copy["edited"]
    personal = {
        p["name"]: p["personal_skill"]
        for p in (await client.get("/api/settings/stimpacks")).json()
    }
    assert personal[key.split("/")[0]] is True
    imported = sp.get_user_stimpacks_dir("default") / "imported-note"
    imported.mkdir()
    (imported / "stimpack.json").write_text(json.dumps({"name": "imported-note"}))
    (imported / "SKILL.md").write_text("---\nname: imported-note\n---\nNote")
    sp._invalidate_cache("default")
    personal = {
        p["name"]: p["personal_skill"]
        for p in (await client.get("/api/settings/stimpacks")).json()
    }
    assert personal["imported-note"] is False

    (skill / "SKILL.md").write_text("---\nname: press-redo\n---\nProof, revised")
    sp._invalidate_cache("default")
    assert (await mine())["original_updated"]
    await edit("keep")
    assert not (await mine())["original_updated"]

    (skill / "SKILL.md").write_text("---\nname: press-redo\n---\nProof, again")
    sp._invalidate_cache("default")
    await edit("disable")
    version = (await client.get("/api/skills/tree", params={"key": key})).json()[
        "version"
    ]
    token = (await edit("delete", version))["restore"]
    assert await mine() is None
    response = await client.post("/api/skills/restore", json={"restore": token})
    assert response.json()["key"] == key
    restored = await mine()
    assert restored["original_updated"] and not restored["enabled"]
    assert (
        await client.post("/api/skills/restore", json={"restore": token})
    ).status_code == 404
    assert (
        await client.post("/api/skills/restore", json={"restore": "../x"})
    ).status_code == 404


async def test_ordinary_chat_creates_then_edits_skill(
    client, db_session, tmp_path, monkeypatch
):
    from agent.v2.tools.write_file import write_file
    from agent.v2.tools.edit_file import edit_file
    from agent_runtime import actor
    from types import SimpleNamespace
    from database import Chat
    from core.profile_context import ProfileScope

    async with db_session() as session:
        chat = Chat(name="Printing")
        session.add(chat)
        await session.commit()
        kw = dict(chat_id=chat.id, session=session, workspace_dir=str(tmp_path))
        with ProfileScope("default"):
            path = "skills/proof-test/SKILL.md"
            original = "---\nname: proof-test\n---\nPortrait"
            assert "Error:" not in await write_file(path, original, **kw)
            monkeypatch.setattr(
                actor, "current_turn", lambda *args: SimpleNamespace(uid="test")
            )
            assert "Error:" not in await edit_file(path, "Portrait", "Landscape", **kw)
            assert "Error:" not in await write_file(
                "skills/proof-test/lib/proof.py", "width=100", **kw
            )
    links = (await client.get("/api/skills/chats", params={"key": "proof-test"})).json()
    assert links[0]["origin"] and links[0]["name"] == "Printing"
    version = (
        await client.get("/api/skills/tree", params={"key": "proof-test"})
    ).json()["version"]
    r = await client.post(
        "/api/skills/edit", json=dict(action="undo", key="proof-test", version=version)
    )
    assert r.is_success
    tree = (await client.get("/api/skills/tree", params={"key": "proof-test"})).json()
    assert len(tree["files"]) == 1
    assert (
        await client.get(
            "/api/skills/file",
            params=dict(key="proof-test", version=tree["version"], path="SKILL.md"),
        )
    ).text == original


async def test_agent_sees_assets_and_copies_a_reference(db_session, tmp_path):
    from database import Asset
    from sqlalchemy import select
    from tests.helpers.media import create_media_item, generate_test_image
    from skill_conversation import tools

    image = tmp_path / "print.png"
    async with db_session() as session:
        await create_media_item(
            session,
            file_path=image,
            file_hash=generate_test_image(image),
            materialize_asset=True,
            extracted_prompt="print reference",
        )
        asset = await session.scalar(select(Asset).order_by(Asset.id.desc()))
        tree = {}
        caller = {tool.name: tool.handler for tool in tools(tree, "default")}
        assert "print" in await caller["search_assets"]({"query": "print"})
        await caller["add_asset"](
            {"asset_id": asset.id, "path": "references/print.png"}
        )
        assert tree["references/print.png"] == image.read_bytes()
