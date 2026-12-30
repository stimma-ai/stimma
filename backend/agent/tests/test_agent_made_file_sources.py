"""What a file the agent makes in code is recorded as made from.

Each output follows its own data: a batch of tool results cropped and saved one
by one lists one source each, whatever order the code works in. One source reads
as an edit of it; several read as a new thing made of them.
"""
import json

import pytest
from PIL import Image
from sqlalchemy import select

from agent.v2.tools.run_code import run_code
from database import Chat, MediaItem, MediaLineage
from tests.helpers.media import create_media_item, generate_test_image

from .test_run_code_v2 import _patch_mock_registry

pytestmark = pytest.mark.asyncio

PHOTOS = 4


@pytest.fixture
async def studio(session, test_chat, tmp_path, monkeypatch):
    """A chat workspace, PHOTOS library photos, and a mock tool that turns photo
    N into its own library result (as a real tool does)."""
    workspace = tmp_path / "workspace"
    output_dir = tmp_path / "output"
    library_dir = tmp_path / "library"
    for d in (workspace, output_dir, library_dir):
        d.mkdir()

    photos: list[int] = []
    results: dict[int, dict] = {}
    for i in range(PHOTOS):
        photo_path = library_dir / f"photo_{i}.png"
        photo = await create_media_item(session, file_path=photo_path, width=40, height=40,
                                        file_hash=generate_test_image(photo_path, 40, 40, color=(10 * i, 0, 0)))
        result_path = library_dir / f"result_{i}.png"
        result_hash = generate_test_image(result_path, 40, 40, color=(0, 40 + 20 * i, 200))
        result = await create_media_item(session, file_path=result_path, width=40, height=40, file_hash=result_hash)
        result.generation_metadata = json.dumps({
            "task_type": "image-to-image", "tool_id": "mock:gen", "prompt": "cut out the subject",
            "source_inputs": [{"media_id": photo.id, "role": "input_image"}],
            "lineage_trace": [{"media_id": photo.id, "task_type": None}],
        })
        photos.append(photo.id)
        results[photo.id] = {"media_id": result.id, "path": str(result_path)}
    await session.commit()

    async def _fake_execute_call_tool(*, tool_id, parameters=None, **kwargs):
        params = parameters or {}
        made = results[params["input_images"][0]]
        return {**made, "width": 40, "height": 40, "seed": 1, "tool_id": tool_id, "tool_name": "Mock Tool",
                "task_type": "image-to-image", "parameters": params,
                "input_media_ids": list(params["input_images"]), "duration_ms": 1}

    async def _noop_validate(*args, **kwargs):
        return []

    monkeypatch.setattr("agent.v2.code_runtime.execute_call_tool", _fake_execute_call_tool)
    monkeypatch.setattr("agent.v2.tools.library._get_default_folder", lambda _=None: str(output_dir))
    monkeypatch.setattr("agent.v2.code_lint.validate_hardcoded_refs", _noop_validate)
    _patch_mock_registry(monkeypatch, task_types=("image-to-image",))
    test_chat.agent_tool_config = json.dumps({"allowed_tools": ["mock:gen"]})
    await session.commit()

    async def run(code: str) -> str:
        return await run_code(code=code, session=session, chat_id=test_chat.id, workspace_dir=workspace)

    return {"run": run, "photos": photos, "results": [results[p]["media_id"] for p in photos],
            "workspace": workspace, "session": session}


async def _sources(session, media_id: int) -> list[int]:
    rows = (await session.execute(select(MediaLineage).where(MediaLineage.media_id == media_id)
                                  .order_by(MediaLineage.source_order))).scalars().all()
    return [r.source_media_id for r in rows]


async def _meta(session, media_id: int) -> dict:
    return json.loads((await session.get(MediaItem, media_id)).generation_metadata)


async def _saved_as(session, name: str) -> int:
    rows = (await session.execute(select(MediaItem.id).where(MediaItem.file_path.like(f"%{name}"))
                                  .order_by(MediaItem.id.desc()))).scalars().all()
    assert rows, f"{name} was not saved"
    return rows[0]


def _printed_json(result: str):
    return json.loads(result.split("\n\n<system-reminder>", 1)[0].strip().splitlines()[-1])


async def test_each_file_of_a_batch_lists_only_its_own_source(studio):
    """The reported case: a tool result per photo, cropped in code and shown.
    Every output used to list every result of the run."""
    await studio["run"](
        "from stimma.tools.image_to_image import gen\n"
        f"for i, photo in enumerate({studio['photos']}):\n"
        "    r = await gen(prompt='cut out the subject', input_images=[photo])\n"
        "    r.open().crop((4, 4, 30, 30)).save(f'cut_{i}.png')\n"
        "    stimma.show(f'cut_{i}.png', role='final')\n"
    )
    session = studio["session"]
    for i, (photo, result) in enumerate(zip(studio["photos"], studio["results"])):
        media_id = await _saved_as(session, f"cut_{i}.png")
        assert await _sources(session, media_id) == [result]
        meta = await _meta(session, media_id)
        assert meta["task_type"] == "agent_edit"
        assert [(s["media_id"], s["role"]) for s in meta["source_inputs"]] == [(result, "source_image")]
        # Only the result is stored here. Library inspection still follows
        # the full history, including the result's old inline snapshot.
        assert [e["media_id"] for e in meta["lineage_trace"]] == [result]
        from agent.v2.library_graph import inspect_media
        detail = (await inspect_media(session, [media_id]))["items"][0]
        assert [e["media_id"] for e in detail["history"]] == [media_id, result, photo]


async def test_load_everything_then_save_everything_keeps_each_source(studio):
    """Order of work is not evidence: results made, opened and turned into
    arrays up front, then written one by one."""
    result = await studio["run"](
        "from stimma.tools.image_to_image import gen\n"
        f"results = [await gen(prompt='cut', input_images=[p]) for p in {studio['photos']}]\n"
        "arrays = [np.asarray(Image.open(r.path)) for r in results]\n"
        "saved = []\n"
        "for i, a in enumerate(arrays):\n"
        "    mask = a[..., 2] > 100\n"
        "    out = np.where(mask[..., None], a, 0).astype(np.uint8)[2:20, 2:20]\n"
        "    Image.fromarray(out).save(f'cut_{i}.png')\n"
        "for i in range(len(arrays)):\n"
        "    saved.append((await stimma.library.save(f'cut_{i}.png'))['media_id'])\n"
        "print(json.dumps(saved))\n"
    )
    saved = _printed_json(result)
    assert [await _sources(studio["session"], m) for m in saved] == [[r] for r in studio["results"]]


async def test_an_image_saved_straight_from_code_keeps_its_source(studio):
    result = studio["results"][0]
    printed = await studio["run"](
        f"crop = Image.open((await stimma.library.get({result})).path).crop((0, 0, 9, 9))\n"
        "print(json.dumps((await stimma.library.save(crop))['media_id']))\n"
    )
    assert await _sources(studio["session"], _printed_json(printed)) == [result]


async def test_several_sources_are_a_new_thing_made_of_them(studio):
    a, b = studio["results"][:2]
    result = await studio["run"](
        f"a, b = Image.open((await stimma.library.get({a})).path), Image.open((await stimma.library.get({b})).path)\n"
        "sheet = Image.new('RGB', (80, 40))\n"
        "sheet.paste(a, (0, 0)); sheet.paste(b, (40, 0))\n"
        "sheet.save('sheet.png')\n"
        "plain = await stimma.library.save('sheet.png')\n"
        "sheet.paste(a, (1, 0)); sheet.save('sheet2.png')\n"
        f"based = await stimma.library.save('sheet2.png', based_on={b})\n"
        "print(json.dumps([plain['media_id'], based['media_id']]))\n"
    )
    session = studio["session"]
    plain, based = _printed_json(result)
    assert await _sources(session, plain) == [a, b]
    meta = await _meta(session, plain)
    assert meta["task_type"] == "agent_compose"
    assert [(s["media_id"], s["role"]) for s in meta["source_inputs"]] == [(a, "image"), (b, "image")]
    # Each input keeps its own history; none of it is this file's.
    assert meta["lineage_trace"] == []
    assert meta.get("tool_id") is None

    # Named as a changed version of b: an edit of b, with a as another input.
    assert await _sources(session, based) == [b, a]
    meta = await _meta(session, based)
    assert meta["task_type"] == "agent_edit"
    assert [(s["media_id"], s["role"]) for s in meta["source_inputs"]] == [(b, "source_image"), (a, "image")]
    assert meta["lineage_trace"][-1]["media_id"] == b


async def test_a_file_made_from_nothing_has_no_sources_and_no_note(studio):
    result = await studio["run"](
        "Image.new('RGB', (20, 20), 'navy').save('swatch.png')\n"
        "print(json.dumps((await stimma.library.save('swatch.png'))['media_id']))\n"
    )
    assert "[sources]" not in result
    media_id = _printed_json(result)
    assert await _sources(studio["session"], media_id) == []
    assert (await _meta(studio["session"], media_id))["task_type"] == "code"


async def test_a_file_whose_sources_were_lost_says_so_and_can_be_completed(studio):
    """Pixels the code moves itself carry no tag. The code is told, and can
    declare the source, before or after the file is saved."""
    photo = studio["results"][0]
    result = await studio["run"](
        f"im = Image.open((await stimma.library.get({photo})).path)\n"
        "raw = Image.new(im.mode, im.size)\n"
        "raw.putdata(list(im.getdata()))\n"
        "raw.putpixel((0, 0), (1, 2, 3))\n"
        "raw.save('raw.png')\n"
        "first = await stimma.library.save('raw.png')\n"
        "raw.putpixel((1, 1), (1, 2, 3))\n"
        "raw.save('raw2.png')\n"
        f"await stimma.record_sources('raw2.png', [{photo}])\n"
        "second = await stimma.library.save('raw2.png')\n"
        "print(json.dumps([first['media_id'], second['media_id']]))\n"
    )
    assert "[sources] raw.png has no full record" in result
    assert "raw2.png has" not in result
    first, second = _printed_json(result)
    assert await _sources(studio["session"], first) == []
    assert await _sources(studio["session"], second) == [photo]
    await studio["run"](f"await stimma.record_sources('raw.png', [{photo}])\n")
    studio["session"].expire_all()
    assert await _sources(studio["session"], first) == [photo]
    meta = await _meta(studio["session"], first)
    assert meta["task_type"] == "agent_edit"
    assert [s["media_id"] for s in meta["source_inputs"]] == [photo]


async def test_showing_an_untouched_result_file_shows_that_library_item(studio):
    """A path whose bytes are a library item is that item, not a disconnected copy."""
    photo = studio["photos"][0]
    session = studio["session"]
    before = len((await session.execute(select(MediaItem.id))).scalars().all())
    await studio["run"](
        "from stimma.tools.image_to_image import gen\n"
        f"r = await gen(prompt='cut', input_images=[{photo}])\n"
        "stimma.show(str(r.path), role='final')\n"
    )
    assert len((await session.execute(select(MediaItem.id))).scalars().all()) == before


async def test_a_made_file_used_as_a_tool_input_keeps_its_history(studio):
    """The implicit import of a workspace file must not cut the chain."""
    from agent.v2.tools.library import resolve_or_import_input_file

    result = studio["results"][0]
    await studio["run"](
        f"Image.open((await stimma.library.get({result})).path).resize((20, 20)).save('small.png')\n"
    )
    session = studio["session"]
    imported = await resolve_or_import_input_file(session, str(studio["workspace"] / "small.png"), studio["workspace"])
    assert await _sources(session, imported) == [result]
    assert (await _meta(session, imported))["task_type"] == "agent_edit"

    # A file with no history is still a plain import.
    Image.new("RGB", (8, 8), "white").save(studio["workspace"] / "blank.png")
    plain = await resolve_or_import_input_file(session, str(studio["workspace"] / "blank.png"), studio["workspace"])
    assert (await _meta(session, plain))["task_type"] == "imported"


async def test_the_apps_own_renders_and_exports_list_what_they_show(studio, monkeypatch):
    """A drawing with a library picture in it, a render of it, an edit of it, a
    layout, and an exported file."""
    import base64
    from pathlib import Path

    from agent.v2.tools.create_layout import create_layout
    from agent.v2.tools.create_svg import create_svg
    from agent.v2.tools.edit_file import edit_file

    session, workspace, result = studio["session"], studio["workspace"], studio["results"][0]
    picture = Path((await session.get(MediaItem, result)).file_path).read_bytes()
    embedded = "data:image/png;base64," + base64.b64encode(picture).decode()

    async def render(*args, **kwargs):
        import io
        buffer = io.BytesIO()
        Image.effect_noise((40, 40), 60).convert("RGB").save(buffer, format="PNG")
        return buffer.getvalue()

    async def render_layout(*args, **kwargs):
        return await render(), 40, 40

    async def checked(*args):
        return None, []

    monkeypatch.setattr("utils.document_render.render_svg_document", render)
    monkeypatch.setattr("utils.document_render.render_layout_bundle", render_layout)
    monkeypatch.setattr("agent.v2.tools.create_svg._render_check", checked)
    chat_id = (await session.execute(select(Chat.id))).scalars().first()
    context = {"session": session, "chat_id": chat_id, "workspace_dir": str(workspace)}

    (workspace / "card.svg").write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40"><image width="40" height="40" href="{embedded}"/></svg>')
    drawing = json.loads(await create_svg(file="card.svg", title="card art", **context))["media_id"]
    assert await _sources(session, drawing) == [result]

    await edit_file(file_path="card.svg", old_string='width="40"', new_string='width="30"', workspace_dir=str(workspace))
    edited = json.loads(await create_svg(file="card.svg", title="card art two", **context))["media_id"]
    assert await _sources(session, edited) == [drawing, result]

    (workspace / "page.png").write_bytes(picture)
    layout = json.loads(await create_layout(html='<img src="page.png">', **context))["media_id"]
    assert await _sources(session, layout) == [result]

    # The same page over another picture is made of that picture alone.
    other = studio["results"][1]
    (workspace / "page.png").write_bytes(Path((await session.get(MediaItem, other)).file_path).read_bytes())
    second = json.loads(await create_layout(html='<img src="page.png">', **context))["media_id"]
    assert await _sources(session, second) == [other]

    printed = await studio["run"](
        "ids = []\n"
        "await stimma.rasterize_svg('card.svg', out='drawn.png')\n"
        f"(await stimma.rasterize_layout({layout})).crop((0, 0, 30, 30)).save('laid_out.png')\n"
        "for name in ('drawn.png', 'laid_out.png'):\n"
        "    ids.append((await stimma.library.save(name))['media_id'])\n"
        "print(json.dumps(ids))\n")
    assert "[sources]" not in printed
    assert [await _sources(session, m) for m in _printed_json(printed)] == [[edited], [layout]]


async def test_a_drawing_rewritten_as_text_says_its_source_is_unknown(studio):
    """A new drawing needs no note; one written after reading another does."""
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 9 9"><circle r="4"/></svg>'
    fresh = await studio["run"](f"open('one.svg', 'w').write({svg!r})\nawait stimma.library.save('one.svg')\n")
    assert "[sources]" not in fresh
    copied = await studio["run"](
        "text = Path('one.svg').read_text().replace('4', '3')\n"
        "Path('two.svg').write_text(text)\nawait stimma.library.save('two.svg')\n")
    assert "[sources] two.svg" in copied


async def test_a_blank_duplicate_never_stands_in_for_the_original(studio):
    """Files saved before copies were recognized left items that say nothing."""
    from pathlib import Path

    from agent.v2.file_sources import library_item_for_file
    session, result = studio["session"], studio["results"][0]
    original = await session.get(MediaItem, result)
    blank = await create_media_item(session, file_path=original.file_path, width=40, height=40, file_hash=original.file_hash)
    blank.generation_metadata = json.dumps({"task_type": "code", "source": "agent_v2_run_code"})
    await session.commit()
    assert blank.id > result
    assert await library_item_for_file(session, Path(original.file_path)) == result


async def test_files_shared_in_a_project_keep_their_history_in_its_other_chats(tmp_path):
    from agent.v2.file_sources import file_digest, note_written, read_ledger
    first, second = (tmp_path / "projects" / "7" / "chats" / n / "workspace" for n in "12")
    shared = tmp_path / "projects" / "7" / "workspace"
    for folder in (first, second, shared):
        folder.mkdir(parents=True)
    Image.new("RGB", (4, 4), "red").save(shared / "made.png")
    note_written(first, shared / "made.png", [41])
    assert read_ledger(second)["files"] == {file_digest(shared / "made.png"): {"sources": [41]}}


async def test_a_download_is_an_import(studio, monkeypatch):
    from agent.v2.tools import browse_web
    from agent.v2.tools.library import library

    async def fetch(url, max_size_mb):
        return (studio["workspace"] / "remote.bin").read_bytes(), "image/png"
    Image.effect_noise((9, 9), 40).save(studio["workspace"] / "remote.bin", format="PNG")
    monkeypatch.setattr(browse_web, "fetch_url_bytes", fetch)
    await browse_web._download("https://example.com/a.png", "a.png", str(studio["workspace"]))
    saved = json.loads(await library(action="save", path="a.png", session=studio["session"], workspace_dir=studio["workspace"]))
    assert "note" not in saved
    assert (await _meta(studio["session"], saved["media_id"]))["task_type"] == "imported"


async def test_declaring_sources_adds_to_what_a_saved_item_already_says(studio):
    """One source seen and one not; an SVG, whose bytes change as it is saved;
    and an inspiration, which stays one."""
    session, (seen, unseen, muse) = studio["session"], studio["results"][:3]
    printed = await studio["run"](
        f"a = Image.open((await stimma.library.get({seen})).path)\n"
        f"b = Image.open((await stimma.library.get({unseen})).path)\n"
        "lost = Image.new('RGB', b.size); lost.putdata(list(b.getdata()))\n"
        "lost.putpixel((0, 0), (9, 9, 9)); lost.save('lost.png')\n"
        "both = Image.new('RGB', (80, 40)); both.paste(a, (0, 0)); both.paste(Image.open('lost.png'), (40, 0))\n"
        "both.save('both.png')\n"
        f"one = await stimma.library.save('both.png', inspired_by={muse})\n"
        "open('mark.svg', 'w').write('<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 9 9\" onload=\"x()\"><circle r=\"4\"/></svg>')\n"
        "two = await stimma.library.save('mark.svg')\n"
        f"await stimma.record_sources('both.png', [{seen}, {unseen}])\n"
        f"await stimma.record_sources('mark.svg', [{unseen}])\n"
        "print(json.dumps([one['media_id'], two['media_id']]))\n")
    assert "[sources] both.png has no full record" in printed
    both, mark = _printed_json(printed)
    session.expire_all()
    assert await _sources(session, both) == [seen, unseen, muse]
    kinds = (await session.execute(select(MediaLineage.relationship_type).where(MediaLineage.media_id == both)
                                   .order_by(MediaLineage.source_order))).scalars().all()
    assert kinds == ["derived", "derived", "inspired"]
    assert [s["media_id"] for s in (await _meta(session, both))["source_inputs"]] == [seen, unseen]
    assert await _sources(session, mark) == [unseen]


async def test_an_unknown_file_given_to_a_tool_says_so_from_either_entry_point(studio, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from agent.v2.tools import call_tool as calls
    session, workspace = studio["session"], studio["workspace"]
    (workspace / "found.png").write_bytes(b"not from here")

    @asynccontextmanager
    async def same_session():
        yield session
    monkeypatch.setattr("database_registry.get_database_registry", lambda: SimpleNamespace(
        get_database=lambda _: SimpleNamespace(async_session_maker=same_session)))
    context = {"workspace_dir": str(workspace)}
    _, media_id = await calls._resolve_input_media_ref("found.png", "input image", context, False)
    assert media_id and "[sources] found.png" in context["_source_notes"][0]

    made = {"media_id": 1, "path": "x.png", "source_notes": context["_source_notes"]}

    async def execute(**kwargs):
        return made
    monkeypatch.setattr(calls, "execute_call_tool", execute)
    assert "[sources] found.png" in await calls.call_tool(tool_id="mock:gen", parameters={"prompt": "a cat like found.png"})
    monkeypatch.setattr("agent.v2.code_runtime.execute_call_tool", execute)
    printed = await studio["run"](
        "from stimma.tools.image_to_image import gen\n"
        f"await gen(prompt='a very long prompt ' * 40 + 'like found.png', input_images=[{studio['photos'][0]}])\n")
    assert "[sources] found.png" in printed


async def test_declaring_sources_leaves_other_items_with_the_same_bytes_alone(studio):
    session, (a, b) = studio["session"], studio["results"][:2]
    printed = await studio["run"](
        "ids = []\n"
        "for name in ('one.png', 'two.png'):\n"
        "    Image.new('RGB', (12, 12), 'navy').save(name)\n"
        f"ids.append((await stimma.library.save('one.png', sources=[{a}]))['media_id'])\n"
        "ids.append((await stimma.library.save('two.png', sources=[]))['media_id'])\n"
        f"await stimma.record_sources('one.png', [{b}])\n"
        "print(json.dumps(ids))\n")
    first, second = _printed_json(printed)
    session.expire_all()
    # Saved as a copy of the first, the second began with its history.
    assert (await _sources(session, first), await _sources(session, second)) == ([a, b], [a])


async def test_a_drawing_that_shows_a_file_beside_it_is_completed_too(studio, monkeypatch):
    from agent.v2.tools.create_svg import create_svg

    async def checked(*args):
        return None, []
    monkeypatch.setattr("agent.v2.tools.create_svg._render_check", checked)
    session, workspace, result = studio["session"], studio["workspace"], studio["results"][0]
    Image.effect_noise((9, 9), 40).save(workspace / "beside.png")
    (workspace / "scene.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 9 9"><circle r="4"/><image href="beside.png"/></svg>')
    chat_id = (await session.execute(select(Chat.id))).scalars().first()
    saved = json.loads(await create_svg(file="scene.svg", title="scene saved", session=session, chat_id=chat_id,
                                        workspace_dir=str(workspace)))["media_id"]
    await studio["run"](f"await stimma.record_sources('scene.svg', [{result}])\n")
    session.expire_all()
    assert await _sources(session, saved) == [result]


async def test_a_shared_file_one_chat_saved_is_completed_from_another(studio, tmp_path):
    from pathlib import Path

    from agent.v2.code_runtime import StimmaSDK
    from agent.v2.file_sources import note_written
    session, (seen, missed) = studio["session"], studio["results"][:2]
    first, second = (tmp_path / "projects" / "7" / "chats" / n / "workspace" for n in "12")
    shared = tmp_path / "projects" / "7" / "workspace"
    for folder in (first, second, shared):
        folder.mkdir(parents=True)

    def sdk(workspace: Path) -> StimmaSDK:
        return StimmaSDK(session=session, chat_id=None, workspace_dir=workspace, project_workspace_dir=shared,
                         interrupt_checker=None)
    Image.effect_noise((9, 9), 40).save(shared / "made.png")
    note_written(first, shared / "made.png", [seen])
    saved = (await sdk(first).library.save(str(shared / "made.png")))["media_id"]
    assert await _sources(session, saved) == [seen]
    await sdk(second).record_sources(str(shared / "made.png"), [seen, missed])
    session.expire_all()
    assert await _sources(session, saved) == [seen, missed]
