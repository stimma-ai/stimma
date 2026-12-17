"""Tests for stimma.draw agent SDK namespace, run_code guardrails, and media_info."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

from agent.v2.prompts import get_system_prompt
from agent.v2.sdk_help import get_sdk_method_help, get_sdk_quick_ref
from agent.v2.tools.media_info import build_media_info
from agent.v2.tools.run_code import run_code
from database import Asset, AssetRevision, MediaLineage
from scalable_image_bundle import SCALABLE_FONT_FORMAT, SCALABLE_SOURCE_FORMAT
from tests.helpers.media import create_media_item

POSTER_SOURCE = '''\
import doodla as dd

@dd.program(size=("4in", "6in"))
def poster(
    p,
    title: str = "OPEN STUDIO",
    photo: dd.Image | None = None,
    accent: dd.Color = "#B84A39",
):
    p.background("#F6F1E7")
    if photo is not None:
        p.image(photo, 0, 0, p.width, p.height * 0.5, fit=dd.COVER)
    p.fill(accent)
    p.text(title, x=p.width * 0.08, y=p.height * 0.65, font="Inter", font_size=p.width * 0.08)
'''


@pytest.mark.asyncio
async def test_prompt_and_sdk_help_cover_scalable_images():
    prompt = get_system_prompt()
    assert "create a print" in prompt
    assert "not sending something to a printer" in prompt
    assert "scalable image" in prompt
    assert "Scalable Image" not in prompt
    assert "stimma.draw" in prompt
    assert "drawing" in prompt
    assert "lettering" in prompt
    assert "smoke" in prompt

    draw_help = get_sdk_method_help("draw")
    assert "stimma.draw.preview" in draw_help
    assert "stimma.draw.render" in draw_help
    assert "stimma.draw.rerender" in draw_help
    assert "stimma.draw.fetch" in draw_help
    assert "stimma.draw.fonts()" in draw_help
    assert "stimma.draw.help(" in draw_help
    quick_ref = get_sdk_quick_ref()
    assert "stimma.draw.preview" in quick_ref
    assert "stimma.draw.help(" in quick_ref
    assert "sdk_help" not in quick_ref.splitlines()[-1]


@pytest.mark.asyncio
async def test_run_code_blocks_direct_doodla_import_with_guidance(session, test_chat, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    out = await run_code(
        code="import doodla as dd",
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "ImportError" in out
    assert "stimma.draw.preview" in out
    assert "write_file" in out


@pytest.mark.asyncio
async def test_draw_sdk_rejects_inline_code_string(session, test_chat, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    out = await run_code(
        code='await stimma.draw.preview("import doodla as dd\\n@dd.program(size=(100, 100))\\ndef f(p): pass")',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "ValueError" in out
    assert "write_file" in out


@pytest.mark.asyncio
async def test_draw_sdk_end_to_end_preview_render_rerender_fetch_and_media_info(session, test_chat, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    # Write program file and a source photo into the workspace
    (workspace / "poster.py").write_text(POSTER_SOURCE, encoding="utf-8")
    photo_path = workspace / "photo.png"
    Image.new("RGBA", (120, 90), (35, 110, 175, 255)).save(photo_path, format="PNG")
    photo_media = await create_media_item(
        session,
        file_path=photo_path,
        file_hash="draw_sdk_photo_hash_1",
        width=120,
        height=90,
    )
    await session.commit()

    # 1. fonts() + preview() (no DB save) + render() + show(role="final")
    code = f"""\
fams = [f["family"] for f in stimma.draw.fonts()]
assert "Inter" in fams

prev = await stimma.draw.preview("poster.py", {{"title": "DRAFT", "photo": {photo_media.id}}})
assert prev.media_id is None
assert max(prev.width, prev.height) == 768
assert prev.physical is True
assert "title" in prev.props_schema

final = await stimma.draw.render("poster.py", {{"title": "OPENING NIGHT", "photo": {photo_media.id}}})
assert final.media_id is not None
assert (final.width, final.height) == (600, 900)
stimma.show(final, role="final")
print(json.dumps({{"media_id": final.media_id, "dpi": final.dpi, "schema_keys": sorted(final.props_schema)}}))
"""
    receipt = await run_code(
        code=code,
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    payload, _ = json.JSONDecoder().raw_decode(receipt.lstrip())
    first_media_id = payload["media_id"]
    assert payload["dpi"] == 150.0
    assert "title" in payload["schema_keys"]
    assert "photo" in payload["schema_keys"]

    # Check lineage and media_info
    lineage_rows = (await session.scalars(
        select(MediaLineage).where(MediaLineage.media_id == first_media_id)
    )).all()
    assert any(row.source_media_id == photo_media.id for row in lineage_rows)

    info = await build_media_info(session, first_media_id)
    assert info["is_scalable_image"] is True
    assert info["scalable_image"]["program_name"] == "poster"
    assert info["scalable_image"]["physical"] is True
    assert info["scalable_image"]["props"]["title"] == "OPENING NIGHT"
    assert all(s["format"] != SCALABLE_FONT_FORMAT for s in info["sidecars"])
    assert any(s["format"] == SCALABLE_SOURCE_FORMAT for s in info["sidecars"])

    # Verify an Asset was materialized by stimma.show(..., role="final")
    rev = await session.scalar(
        select(AssetRevision).where(AssetRevision.primary_media_id == first_media_id)
    )
    assert rev is not None
    asset = await session.get(Asset, rev.asset_id)
    assert asset is not None

    # 2. rerender() by explicit asset_id= + fetch() back to workspace
    code2 = f"""\
r2 = await stimma.draw.rerender(asset_id={asset.id}, props={{"title": "CLOSING NIGHT"}})
assert r2.media_id is not None and r2.media_id != {first_media_id}
assert (r2.width, r2.height) == (600, 900)
stimma.show(r2, role="final", revises={asset.id})

fetched = await stimma.draw.fetch(r2.media_id, dest="fetched_poster.py")
print(json.dumps({{"r2_id": r2.media_id, "fetched_path": fetched["path"], "title": fetched["props"]["title"]}}))
"""
    receipt2 = await run_code(
        code=code2,
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    p2, _ = json.JSONDecoder().raw_decode(receipt2.lstrip())
    assert p2["fetched_path"] == "fetched_poster.py"
    assert p2["title"] == "CLOSING NIGHT"
    assert (workspace / "fetched_poster.py").read_text(encoding="utf-8") == POSTER_SOURCE

    # Asset now has revision 2 pointing at r2
    revs = (await session.scalars(
        select(AssetRevision).where(AssetRevision.asset_id == asset.id)
    )).all()
    assert len(revs) == 2
    assert any(r.primary_media_id == p2["r2_id"] for r in revs)


@pytest.mark.asyncio
async def test_draw_sdk_enforces_workspace_jail_on_all_paths(session, test_chat, tmp_path):
    """S2: Program reads, font reads, image reads, preview(out=...), and fetch(dest=...) stay inside workspace."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    outside_py = outside / "escape.py"
    outside_py.write_text(POSTER_SOURCE, encoding="utf-8")
    outside_img = outside / "secret.png"
    Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(outside_img, format="PNG")
    outside_font = outside / "secret.ttf"
    outside_font.write_bytes(b"fake-ttf")

    (workspace / "poster.py").write_text(POSTER_SOURCE, encoding="utf-8")

    # Program path outside workspace blocked
    out1 = await run_code(
        code=f'await stimma.draw.preview({str(outside_py)!r})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out1

    # preview(out=...) outside workspace blocked
    escape_out = outside / "escaped_preview.png"
    out2 = await run_code(
        code=f'await stimma.draw.preview("poster.py", out={str(escape_out)!r})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out2
    assert not escape_out.exists()

    # Image prop outside workspace blocked
    out3 = await run_code(
        code=f'await stimma.draw.preview("poster.py", {{"photo": {str(outside_img)!r}}})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out3

    # Font path outside workspace blocked
    out4 = await run_code(
        code=f'await stimma.draw.preview("poster.py", fonts=[{str(outside_font)!r}])',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out4

    # Render a valid Scalable Image, then verify fetch(dest=...) outside workspace is blocked
    render_out = await run_code(
        code='r = await stimma.draw.render("poster.py")\nprint(json.dumps({"id": r.media_id}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    mid = json.JSONDecoder().raw_decode(render_out.lstrip())[0]["id"]

    escape_fetch = outside / "stolen.py"
    out5 = await run_code(
        code=f'await stimma.draw.fetch({mid}, dest={str(escape_fetch)!r})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out5
    assert not escape_fetch.exists()


@pytest.mark.asyncio
async def test_draw_sdk_explicit_asset_id_avoids_media_id_collision(session, test_chat, tmp_path):
    """S6: Positional integer is strictly media_id; asset_id= is explicit and immune to ID collisions."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "poster.py").write_text(POSTER_SOURCE, encoding="utf-8")

    # Render two scalable images: media A (title="FIRST") and media B (title="SECOND").
    # Commit ONLY media B as Asset #1 so asset.id (1) collides with media A's id (1)!
    code = """\
r1 = await stimma.draw.render("poster.py", {"title": "FIRST"})
r2 = await stimma.draw.render("poster.py", {"title": "SECOND"})
stimma.show(r2, role="final")
print(json.dumps({"m1": r1.media_id, "m2": r2.media_id}))
"""
    out = await run_code(code=code, session=session, chat_id=test_chat.id, workspace_dir=workspace)
    ids = json.JSONDecoder().raw_decode(out.lstrip())[0]
    m1_id, m2_id = ids["m1"], ids["m2"]

    rev = await session.scalar(select(AssetRevision).where(AssetRevision.primary_media_id == m2_id))
    assert rev is not None
    asset_id = rev.asset_id
    assert asset_id == m1_id  # Exact ID collision: Asset(1) -> Media(2), while Media(1) is another Scalable Image

    # Bare positional int selects Media(1) ("FIRST"), NOT Asset(1) ("SECOND")
    out_media = await run_code(
        code=f'info = await stimma.draw.fetch({m1_id}, dest="from_media.py")\nprint(json.dumps(info["props"]))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    props_from_media = json.JSONDecoder().raw_decode(out_media.lstrip())[0]
    assert props_from_media["title"] == "FIRST"

    # Explicit asset_id=1 selects Asset(1) -> Media(2) ("SECOND")
    out_asset = await run_code(
        code=f'info = await stimma.draw.fetch(asset_id={asset_id}, dest="from_asset.py")\nprint(json.dumps(info["props"]))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    props_from_asset = json.JSONDecoder().raw_decode(out_asset.lstrip())[0]
    assert props_from_asset["title"] == "SECOND"

    # Passing both target and asset_id raises ValueError
    out_both = await run_code(
        code=f'await stimma.draw.fetch({m1_id}, asset_id={asset_id})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "ValueError" in out_both


@pytest.mark.asyncio
async def test_draw_sdk_preserves_explicit_empty_image_list_on_render_and_rerender(session, test_chat, tmp_path):
    """S7: Required list[dd.Image] passed [] survives render, reload, and rerender (and clears prior pins)."""
    from core.profile_context import get_current_profile
    from scalable_image_bundle import load_scalable_source

    workspace = tmp_path / "ws"
    workspace.mkdir()
    collage_src = """\
import doodla as dd

@dd.program(size=(300, 200))
def collage(p, photos: list[dd.Image], title: str = "GALLERY"):
    p.background("#FAF7F2")
    if photos:
        p.image(photos[0], 0, 0, p.width, p.height * 0.5, fit=dd.COVER)
    p.fill("#222222")
    p.text(f"{title} ({len(photos)})", x=20, y=150, font="Inter", font_size=24)
"""
    (workspace / "collage.py").write_text(collage_src, encoding="utf-8")
    img_path = workspace / "sample.png"
    Image.new("RGBA", (64, 64), (50, 120, 200, 255)).save(img_path, format="PNG")
    img_media = await create_media_item(
        session,
        file_path=img_path,
        file_hash="collage_sample_hash_1",
        width=64,
        height=64,
    )
    await session.commit()

    # 1. Render with explicit empty list [] on required list[dd.Image] prop
    out_empty = await run_code(
        code='r = await stimma.draw.render("collage.py", {"photos": [], "title": "EMPTY"})\nprint(json.dumps({"id": r.media_id}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    empty_id = json.JSONDecoder().raw_decode(out_empty.lstrip())[0]["id"]
    loaded_empty = await load_scalable_source(session, empty_id, get_current_profile())
    assert loaded_empty is not None
    assert loaded_empty.bundle["pinned_media"]["photos"] == []
    assert loaded_empty.staged_images["photos"] == []

    # Re-rendering without overriding photos still works because [] was preserved in bundle
    out_empty_rr = await run_code(
        code=f'r2 = await stimma.draw.rerender({empty_id}, {{"title": "STILL EMPTY"}})\nprint(json.dumps({{"id": r2.media_id}}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    rr_empty_id = json.JSONDecoder().raw_decode(out_empty_rr.lstrip())[0]["id"]
    loaded_rr = await load_scalable_source(session, rr_empty_id, get_current_profile())
    assert loaded_rr is not None
    assert loaded_rr.bundle["pinned_media"]["photos"] == []

    # 2. Render with a photo, then rerender overriding photos=[] clears prior pinned media IDs
    out_with = await run_code(
        code=f'r = await stimma.draw.render("collage.py", {{"photos": [{img_media.id}]}})\n'
             f'r_cleared = await stimma.draw.rerender(r.media_id, {{"photos": []}})\n'
             f'print(json.dumps({{"cleared_id": r_cleared.media_id}}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    cleared_id = json.JSONDecoder().raw_decode(out_with.lstrip())[0]["cleared_id"]
    loaded_cleared = await load_scalable_source(session, cleared_id, get_current_profile())
    assert loaded_cleared is not None
    assert loaded_cleared.bundle["pinned_media"]["photos"] == []
    assert loaded_cleared.staged_images["photos"] == []


@pytest.mark.asyncio
async def test_draw_sdk_blocks_dangling_symlinks_on_render_preview_and_fetch(session, test_chat, tmp_path):
    """S2: Dangling symlinks in the workspace are never followed by render(), preview(), or fetch()."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    (workspace / "card.py").write_text(POSTER_SOURCE, encoding="utf-8")

    outside_png = outside / "escaped.png"
    (workspace / "card.png").symlink_to(outside_png)

    # 1. render() skips the dangling card.png symlink and writes to a fresh file inside workspace
    out_r = await run_code(
        code='r = await stimma.draw.render("card.py", dpi=72)\nprint(json.dumps({"id": r.media_id, "path": str(r.path)}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    rendered = json.JSONDecoder().raw_decode(out_r.lstrip())[0]
    assert not outside_png.exists()
    assert rendered["path"] != "card.png"

    # 2. preview(out="card.png") refuses to write through the dangling symlink
    out_p = await run_code(
        code='await stimma.draw.preview("card.py", out="card.png", dpi=72)',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out_p
    assert not outside_png.exists()

    # 3. fetch(dest=...) refuses a dangling symlink destination
    outside_py = outside / "escaped.py"
    (workspace / "bad_dest.py").symlink_to(outside_py)
    out_f_bad = await run_code(
        code=f'await stimma.draw.fetch({rendered["id"]}, dest="bad_dest.py")',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "PermissionError" in out_f_bad
    assert not outside_py.exists()

    # 4. Implicit fetch skips a dangling symlink at card.py and allocates a safe filename
    (workspace / "card.py").unlink()
    outside_implicit = outside / "implicit_escaped.py"
    (workspace / "card.py").symlink_to(outside_implicit)
    out_f_ok = await run_code(
        code=f'info = await stimma.draw.fetch({rendered["id"]})\nprint(json.dumps({{"path": info["path"]}}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    fetched = json.JSONDecoder().raw_decode(out_f_ok.lstrip())[0]
    assert not outside_implicit.exists()
    assert fetched["path"] != "card.py"
    assert (workspace / fetched["path"]).is_file()


@pytest.mark.asyncio
async def test_draw_sdk_unitless_rerender_preserves_saved_dimensions_and_explicit_none(session, test_chat, tmp_path):
    """S13 & S8: Prop-only rerender preserves custom unitless dimensions and explicit None on nullable list[Image]."""
    from core.profile_context import get_current_profile
    from scalable_image_bundle import load_scalable_source

    workspace = tmp_path / "ws"
    workspace.mkdir()
    src = """\
import doodla as dd

@dd.program(size=(400, 200))
def banner(p, title: str = "HI", gallery: list[dd.Image] | None = []):
    p.background("#FF0000" if gallery is None else "#00FF00")
    p.fill("#FFFFFF")
    p.text(title, x=p.width / 2, y=p.height / 2, font="Inter", font_size=24, align="center")
"""
    (workspace / "banner.py").write_text(src, encoding="utf-8")

    out = await run_code(
        code=(
            'r1 = await stimma.draw.render("banner.py", {"title": "V1", "gallery": None}, width=600, height=300)\n'
            'r2 = await stimma.draw.rerender(r1.media_id, {"title": "V2"})\n'
            'print(json.dumps({"w1": r1.width, "h1": r1.height, "w2": r2.width, "h2": r2.height, "id2": r2.media_id}))'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    data = json.JSONDecoder().raw_decode(out.lstrip())[0]
    assert (data["w1"], data["h1"]) == (600, 300)
    assert (data["w2"], data["h2"]) == (600, 300)

    loaded = await load_scalable_source(session, data["id2"], get_current_profile())
    assert loaded is not None
    assert "gallery" in loaded.bundle["props"]
    assert loaded.bundle["props"]["gallery"] is None
    assert "gallery" not in loaded.bundle["pinned_media"]


@pytest.mark.asyncio
async def test_draw_sdk_fetch_preserves_pinned_media_fonts_and_dimensions_across_structural_edit(
    session, test_chat, tmp_path
):
    """S16: fetch() returns merged props (incl. pinned media), extracted fonts, and saved size for structural edits."""
    from core.profile_context import get_current_profile
    from scalable_image_bundle import load_scalable_source

    workspace = tmp_path / "ws"
    workspace.mkdir()

    custom_font = workspace / "brand_display.ttf"
    custom_font_bytes = b"\x00\x01\x00\x00custom-brand-display-font-bytes"
    custom_font.write_bytes(custom_font_bytes)

    photo_path = workspace / "hero_photo.png"
    Image.new("RGBA", (80, 80), (40, 140, 90, 255)).save(photo_path, format="PNG")
    photo_media = await create_media_item(
        session,
        file_path=photo_path,
        file_hash="fetch_structural_hero_hash_1",
        width=80,
        height=80,
    )
    await session.commit()

    prog_src = """\
import doodla as dd

@dd.program(size=(400, 200))
def hero_banner(p, hero: dd.Image, title: str = "ORIGINAL"):
    p.background("#112233")
    p.image(hero, 0, 0, p.width * 0.4, p.height, fit=dd.COVER)
    p.fill("#FFFFFF")
    p.text(title, x=p.width * 0.45, y=p.height / 2, font="Inter", font_size=24)
"""
    (workspace / "hero_banner.py").write_text(prog_src, encoding="utf-8")

    # 1. Render with pinned photo, custom font, non-default seed/t, and custom unitless dimensions
    out1 = await run_code(
        code=(
            f'r1 = await stimma.draw.render("hero_banner.py", '
            f'{{"hero": {photo_media.id}, "title": "LAUNCH"}}, '
            f'seed=42, t=0.5, width=500, height=250, fonts=["{custom_font.name}"])\n'
            f'print(json.dumps({{"id": r1.media_id, "w": r1.width, "h": r1.height}}))'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    first = json.JSONDecoder().raw_decode(out1.lstrip())[0]
    assert (first["w"], first["h"]) == (500, 250)

    # 2. Remove original workspace files to simulate a fresh turn, then fetch() and perform structural edit
    (workspace / "hero_banner.py").unlink()
    custom_font.unlink()

    out2 = await run_code(
        code=(
            f'info = await stimma.draw.fetch({first["id"]})\n'
            'with open(info["path"], "r", encoding="utf-8") as fh:\n'
            '    src = fh.read().replace("#112233", "#331122")\n'
            'with open(info["path"], "w", encoding="utf-8") as fh:\n'
            '    fh.write(src)\n'
            'size_kw = {"dpi": info["default_dpi"]} if info["physical"] else {"width": info["width"], "height": info["height"]}\n'
            'r2 = await stimma.draw.render(\n'
            '    info["path"], info["props"], seed=info["seed"], t=info["t"], fonts=info["fonts"], **size_kw\n'
            ')\n'
            'print(json.dumps({\n'
            '    "info_props": info["props"],\n'
            '    "info_fonts": info["fonts"],\n'
            '    "info_w": info["width"],\n'
            '    "info_h": info["height"],\n'
            '    "id2": r2.media_id,\n'
            '    "w2": r2.width,\n'
            '    "h2": r2.height,\n'
            '    "seed2": r2.seed,\n'
            '}))'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    second = json.JSONDecoder().raw_decode(out2.lstrip())[0]
    assert second["info_props"]["hero"] == photo_media.id
    assert second["info_props"]["title"] == "LAUNCH"
    assert len(second["info_fonts"]) == 1
    assert (workspace / second["info_fonts"][0]).is_file()
    assert (second["info_w"], second["info_h"]) == (500, 250)
    assert (second["w2"], second["h2"]) == (500, 250)
    assert second["seed2"] == 42

    loaded2 = await load_scalable_source(session, second["id2"], get_current_profile())
    assert loaded2 is not None
    assert loaded2.bundle["pinned_media"]["hero"] == photo_media.id
    assert loaded2.bundle["t"] == 0.5
    assert len(loaded2.pinned_fonts) == 1
    assert "#331122" in loaded2.bundle["program_source"]


@pytest.mark.asyncio
async def test_draw_sdk_concurrent_renders_do_not_collide(session, session_factory, test_chat, tmp_path, monkeypatch):
    """Round 4 B3: concurrent renders of the same program reserve distinct workspace PNGs without overwriting."""
    from types import SimpleNamespace
    from database import MediaItem

    fake_db = SimpleNamespace(async_session_maker=session_factory)
    monkeypatch.setattr(
        "database_registry.get_database_registry",
        lambda: SimpleNamespace(get_database=lambda _profile_id: fake_db),
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    src = """\
import doodla as dd

@dd.program(size=(120, 80))
def swatch(p, bg: dd.Color = "#FF0000"):
    p.background(bg)
"""
    (workspace / "swatch.py").write_text(src, encoding="utf-8")

    out = await run_code(
        code=(
            "import asyncio\n"
            'r1, r2 = await asyncio.gather(\n'
            '    stimma.draw.render("swatch.py", {"bg": "#FF0000"}),\n'
            '    stimma.draw.render("swatch.py", {"bg": "#0000FF"}),\n'
            ")\n"
            'print(json.dumps({"id1": r1.media_id, "p1": r1.path, "id2": r2.media_id, "p2": r2.path}))'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    data = json.JSONDecoder().raw_decode(out.lstrip())[0]
    assert data["id1"] != data["id2"]
    assert data["p1"] != data["p2"]

    m1 = await session.get(MediaItem, data["id1"])
    m2 = await session.get(MediaItem, data["id2"])
    assert m1 is not None and m2 is not None
    with Image.open(m1.file_path) as img1:
        assert img1.convert("RGB").getpixel((10, 10)) == (255, 0, 0)
    with Image.open(m2.file_path) as img2:
        assert img2.convert("RGB").getpixel((10, 10)) == (0, 0, 255)


@pytest.mark.asyncio
async def test_draw_sdk_render_rolls_back_media_when_sidecar_attach_fails(
    session, test_chat, tmp_path, monkeypatch
):
    """Round 4/5/6 S15a: failure/cancellation rolls back DB and cleans <profile>/objects while preserving shared and committed files."""
    import asyncio
    import gc

    import agent.v2.draw_sdk as draw_sdk_mod
    from core.profile_context import get_current_profile
    from database import MediaItem, StorageObject
    from storage_service import managed_object_root, object_path

    profile_id = get_current_profile()
    objects_root = managed_object_root(profile_id)
    objects_root.mkdir(parents=True, exist_ok=True)

    def _snapshot_files(root: Path) -> set[Path]:
        if not root.exists():
            return set()
        return {p for p in root.rglob("*") if p.is_file() or p.is_symlink()}

    workspace = tmp_path / "ws"
    workspace.mkdir()
    src = """\
import doodla as dd

@dd.program(size=(120, 80))
def card(p, bg: dd.Color = "#224466"):
    p.background(bg)
"""
    (workspace / "card.py").write_text(src, encoding="utf-8")

    # 1. Partial sidecar staging + gc.collect() + RuntimeError rolls back DB, workspace PNG, compat link, and all unshared CAS blobs
    before_ids = set((await session.execute(select(MediaItem.id))).scalars().all())
    before_files = _snapshot_files(objects_root)
    real_attach = draw_sdk_mod.attach_scalable_source

    async def _stage_then_boom(*args, **kwargs):
        await real_attach(*args, **kwargs)
        gc.collect()
        raise RuntimeError("simulated sidecar failure")

    monkeypatch.setattr(draw_sdk_mod, "attach_scalable_source", _stage_then_boom)

    out = await run_code(
        code='await stimma.draw.render("card.py", {"bg": "#224466"})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "simulated sidecar failure" in out
    assert set((await session.execute(select(MediaItem.id))).scalars().all()) == before_ids
    assert not (workspace / "card.png").exists()
    assert _snapshot_files(objects_root) == before_files

    # 2. CancelledError during before_commit also rolls back DB and <profile>/objects cleanly
    async def _cancel(*args, **kwargs):
        await real_attach(*args, **kwargs)
        gc.collect()
        raise asyncio.CancelledError()

    monkeypatch.setattr(draw_sdk_mod, "attach_scalable_source", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await run_code(
            code='await stimma.draw.render("card.py", {"bg": "#335577"})',
            session=session,
            chat_id=test_chat.id,
            workspace_dir=workspace,
        )
    assert set((await session.execute(select(MediaItem.id))).scalars().all()) == before_ids
    assert not (workspace / "card.png").exists()
    assert _snapshot_files(objects_root) == before_files

    # 3. Shared managed CAS object from an existing committed render is preserved when an identical render fails
    monkeypatch.undo()
    ok_out = await run_code(
        code='r = await stimma.draw.render("card.py", {"bg": "#446688"})\nprint(json.dumps({"id": r.media_id}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    ok_id = json.JSONDecoder().raw_decode(ok_out.lstrip())[0]["id"]
    ok_media = await session.get(MediaItem, ok_id)
    assert ok_media is not None and ok_media.storage_object_id is not None
    ok_storage = await session.get(StorageObject, ok_media.storage_object_id)
    assert ok_storage is not None
    shared_blob = object_path(profile_id, ok_storage.object_key)
    assert shared_blob.is_file()
    files_after_first = _snapshot_files(objects_root)

    async def _boom(*args, **kwargs):
        raise RuntimeError("simulated sidecar failure")

    monkeypatch.setattr(draw_sdk_mod, "attach_scalable_source", _boom)
    fail_out = await run_code(
        code='await stimma.draw.render("card.py", {"bg": "#446688"})',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "simulated sidecar failure" in fail_out
    assert shared_blob.is_file()
    assert _snapshot_files(objects_root) == files_after_first

    # 4. If a queued commit completes before CancelledError surfaces, compatibility link & CAS blob are preserved
    monkeypatch.undo()
    from sqlalchemy.ext.asyncio import AsyncSession

    before_post_commit_ids = set((await session.execute(select(MediaItem.id))).scalars().all())
    real_commit = AsyncSession.commit
    cancelled_once = False

    async def _commit_then_cancel(self):
        nonlocal cancelled_once
        await real_commit(self)
        if not cancelled_once:
            current_ids = set((await self.execute(select(MediaItem.id))).scalars().all())
            if current_ids - before_post_commit_ids:
                cancelled_once = True
                raise asyncio.CancelledError()

    monkeypatch.setattr(AsyncSession, "commit", _commit_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await run_code(
            code='await stimma.draw.render("card.py", {"bg": "#557799"})',
            session=session,
            chat_id=test_chat.id,
            workspace_dir=workspace,
        )
    assert cancelled_once
    new_ids = set((await session.execute(select(MediaItem.id))).scalars().all()) - before_post_commit_ids
    assert len(new_ids) == 1
    committed_media = await session.get(MediaItem, next(iter(new_ids)))
    assert committed_media is not None
    assert Path(committed_media.file_path).is_file()

    # 5. External task.cancel() while _install_verified is running in the worker thread
    # (before publishing the sidecar CAS blob and before StorageObject row creation)
    # waits for the worker to finish publishing and then rolls back cleanly with zero leftover files.
    monkeypatch.undo()
    import threading
    import storage_service as storage_mod
    from database import StorageObject

    before_gap_ids = set((await session.execute(select(MediaItem.id))).scalars().all())
    before_gap_storage_ids = set((await session.execute(select(StorageObject.id))).scalars().all())
    before_gap_files = _snapshot_files(objects_root)
    real_install = storage_mod._install_verified
    real_rollback = AsyncSession.rollback
    install_calls = 0
    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_finished = threading.Event()
    sidecar_published = False
    published_dst: Path | None = None
    rollback_saw_worker_finished: list[bool] = []

    def _block_then_install_sidecar(src_path, dst_path, expected_hash):
        nonlocal install_calls, sidecar_published, published_dst
        install_calls += 1
        # 1st install is the primary PNG; 2nd install is the scalable_image.source sidecar blob.
        if install_calls == 2:
            worker_entered.set()
            worker_release.wait(timeout=5.0)
            try:
                real_install(src_path, dst_path, expected_hash)
                if Path(dst_path).is_file():
                    sidecar_published = True
                    published_dst = Path(dst_path)
            finally:
                worker_finished.set()
            return
        real_install(src_path, dst_path, expected_hash)

    async def _track_rollback(self):
        if install_calls >= 2:
            rollback_saw_worker_finished.append(worker_finished.is_set())
        return await real_rollback(self)

    monkeypatch.setattr(storage_mod, "_install_verified", _block_then_install_sidecar)
    monkeypatch.setattr(AsyncSession, "rollback", _track_rollback)
    task = asyncio.create_task(
        run_code(
            code='await stimma.draw.render("card.py", {"bg": "#6688AA"})',
            session=session,
            chat_id=test_chat.id,
            workspace_dir=workspace,
        )
    )
    try:
        while not worker_entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "Rollback must wait for in-flight _install_verified worker before unlinking"
        assert not rollback_saw_worker_finished, "DB rollback started before _install_verified finished"
        worker_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        worker_release.set()

    assert install_calls == 2
    assert sidecar_published and published_dst is not None, "Sidecar blob must have published before rollback"
    assert rollback_saw_worker_finished and all(rollback_saw_worker_finished), (
        "Rollback must observe _install_verified completion before cleaning up"
    )
    assert not published_dst.exists()
    assert set((await session.execute(select(MediaItem.id))).scalars().all()) == before_gap_ids
    assert set((await session.execute(select(StorageObject.id))).scalars().all()) == before_gap_storage_ids
    assert _snapshot_files(objects_root) == before_gap_files


@pytest.mark.asyncio
async def test_run_with_dup_fd_closes_dup_when_queued_job_is_cancelled(tmp_path):
    """Round 7 Item 2: cancelling a queued run_with_dup_fd job closes the dup'd fd without leaking."""
    import asyncio
    import concurrent.futures
    import os
    import threading

    from scalable_image_worker import open_confined_root_fd, run_with_dup_fd

    ws = tmp_path / "ws"
    ws.mkdir()
    root_fd = open_confined_root_fd(ws)
    loop = asyncio.get_running_loop()
    gate = threading.Event()
    started = threading.Event()
    ran_second = False

    def _blocker():
        started.set()
        gate.wait(timeout=5.0)

    def _should_not_run(dup_fd):
        nonlocal ran_second
        ran_second = True
        return dup_fd

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    old_executor = getattr(loop, "_default_executor", None)
    loop.set_default_executor(pool)
    opened_dups: list[int] = []
    closed_fds: list[int] = []
    import scalable_image_worker as worker_mod

    real_dup = worker_mod.os.dup
    real_close = worker_mod.os.close

    def _track_dup(fd):
        d = real_dup(fd)
        opened_dups.append(d)
        return d

    def _track_close(fd):
        closed_fds.append(fd)
        return real_close(fd)

    worker_mod.os.dup = _track_dup
    worker_mod.os.close = _track_close
    try:
        block_fut = loop.run_in_executor(None, _blocker)
        while not started.is_set():
            await asyncio.sleep(0.01)
        task = asyncio.create_task(run_with_dup_fd(_should_not_run, root_fd))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        gate.set()
        await block_fut
    finally:
        gate.set()
        worker_mod.os.dup = real_dup
        worker_mod.os.close = real_close
        if old_executor is not None:
            loop.set_default_executor(old_executor)
        else:
            loop._default_executor = None
        pool.shutdown(wait=True)
        os.close(root_fd)

    assert not ran_second
    assert len(opened_dups) == 1
    assert opened_dups[0] in closed_fds


@pytest.mark.asyncio
async def test_draw_sdk_pins_font_snapshot_before_worker_and_rejects_missing_font_file(
    session, test_chat, tmp_path, monkeypatch
):
    """Round 4 S15b: persisted scalable_image.font matches the exact pre-worker bytes, and missing font_files raise."""
    import agent.v2.draw_sdk as draw_sdk_mod
    from core.profile_context import get_current_profile
    from database import MediaItem
    from scalable_image_bundle import attach_scalable_source, load_scalable_source

    workspace = tmp_path / "ws"
    workspace.mkdir()
    font_path = workspace / "brand.ttf"
    orig_bytes = b"\x00\x01\x00\x00original-brand-font-snapshot-v1"
    mutated_bytes = b"\x00\x01\x00\x00mutated-brand-font-snapshot-v2"
    font_path.write_bytes(orig_bytes)

    src = """\
import doodla as dd

@dd.program(size=(120, 80))
def card(p):
    p.background("#112233")
"""
    (workspace / "card.py").write_text(src, encoding="utf-8")

    real_run_worker = draw_sdk_mod.run_scalable_worker

    async def _mutating_worker(req, **kwargs):
        res = await real_run_worker(req, **kwargs)
        # Mutate the workspace font file after worker finishes but before sidecar attachment
        font_path.write_bytes(mutated_bytes)
        return res

    monkeypatch.setattr(draw_sdk_mod, "run_scalable_worker", _mutating_worker)

    out = await run_code(
        code='r = await stimma.draw.render("card.py", fonts=["brand.ttf"])\nprint(json.dumps({"id": r.media_id}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    media_id = json.JSONDecoder().raw_decode(out.lstrip())[0]["id"]
    loaded = await load_scalable_source(session, media_id, get_current_profile())
    assert loaded is not None
    assert len(loaded.pinned_fonts) == 1
    assert Path(loaded.pinned_fonts[0]["path"]).read_bytes() == orig_bytes
    assert font_path.read_bytes() == mutated_bytes

    media_row = await session.get(MediaItem, media_id)
    assert media_row is not None
    with pytest.raises(FileNotFoundError):
        await attach_scalable_source(
            session,
            media=media_row,
            profile_id=get_current_profile(),
            program_source=src,
            filename="card.py",
            worker_result={"program_name": "card", "document_width": 120, "document_height": 80, "physical": False},
            pinned_media={},
            font_files=[workspace / "does_not_exist.ttf"],
        )


@pytest.mark.asyncio
async def test_draw_sdk_multifile_selector_and_non_shrinking_sizing_replay(
    session, test_chat, tmp_path
):
    """Round 4 S16a/S16b: rerender() and fetch() preserve :program_name selector and exact width-only sizing without rounding shrink."""
    from database import MediaItem

    workspace = tmp_path / "ws"
    workspace.mkdir()
    src = """\
import doodla as dd

@dd.program(size=(100, 91))
def front(p):
    p.background("#FF0000")

@dd.program(size=(100, 91))
def back(p, accent: dd.Color = "#0000FF"):
    p.background(accent)
"""
    (workspace / "double.py").write_text(src, encoding="utf-8")

    # 1. Render :back with width=106 (100x91 -> 106x96; passing both width=106,height=96 would shrink to 105x96)
    out1 = await run_code(
        code=(
            'r1 = await stimma.draw.render("double.py:back", width=106)\n'
            'r2 = await stimma.draw.rerender(r1.media_id, {"accent": "#00AA55"})\n'
            'print(json.dumps({"id1": r1.media_id, "w1": r1.width, "h1": r1.height, '
            '"id2": r2.media_id, "w2": r2.width, "h2": r2.height}))'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    d1 = json.JSONDecoder().raw_decode(out1.lstrip())[0]
    assert (d1["w1"], d1["h1"]) == (106, 96)
    assert (d1["w2"], d1["h2"]) == (106, 96)

    m1 = await session.get(MediaItem, d1["id1"])
    m2 = await session.get(MediaItem, d1["id2"])
    assert m1 is not None and m2 is not None
    with Image.open(m1.file_path) as img1:
        assert img1.convert("RGB").getpixel((10, 10)) == (0, 0, 255)
    with Image.open(m2.file_path) as img2:
        assert img2.convert("RGB").getpixel((10, 10)) == (0, 170, 85)

    # 2. Fetch into a fresh turn, edit back(), preview & render using info["ref"] and **info["sizing"]
    (workspace / "double.py").unlink()
    out2 = await run_code(
        code=(
            f'info = await stimma.draw.fetch({d1["id2"]})\n'
            'with open(info["path"], "r", encoding="utf-8") as fh:\n'
            '    edited = fh.read().replace("p.background(accent)", "p.background(\\"#223344\\")")\n'
            'with open(info["path"], "w", encoding="utf-8") as fh:\n'
            '    fh.write(edited)\n'
            'prev = await stimma.draw.preview(info["ref"], info["props"], seed=info["seed"], t=info["t"], fonts=info["fonts"])\n'
            'r3 = await stimma.draw.render(\n'
            '    info["ref"], info["props"], seed=info["seed"], t=info["t"], fonts=info["fonts"], **info["sizing"]\n'
            ')\n'
            'print(json.dumps({"ref": info["ref"], "sizing": info["sizing"], '
            '"prev_path": prev.path, "id3": r3.media_id, "w3": r3.width, "h3": r3.height}))'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    d2 = json.JSONDecoder().raw_decode(out2.lstrip())[0]
    assert d2["ref"].endswith(":back")
    assert d2["sizing"] == {"width": 106}
    assert (d2["w3"], d2["h3"]) == (106, 96)
    m3 = await session.get(MediaItem, d2["id3"])
    assert m3 is not None
    with Image.open(m3.file_path) as img3:
        assert img3.convert("RGB").getpixel((10, 10)) == (0x22, 0x33, 0x44)


@pytest.mark.asyncio
async def test_draw_sdk_render_reads_png_via_pinned_root_fd_across_workspace_swap(
    session, test_chat, tmp_path, monkeypatch
):
    """Round 5 Item 2: swapping workspace_dir after worker finishes cannot substitute persisted PNG bytes."""
    import agent.v2.draw_sdk as draw_sdk_mod
    from database import MediaItem

    workspace = tmp_path / "ws"
    workspace.mkdir()
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    Image.new("RGB", (120, 80), (255, 0, 0)).save(decoy / "card.png", format="PNG")

    src = """\
import doodla as dd

@dd.program(size=(120, 80))
def card(p):
    p.background("#00CC44")
"""
    (workspace / "card.py").write_text(src, encoding="utf-8")

    real_worker = draw_sdk_mod.run_scalable_worker

    async def _swap_workspace_after_worker(req, **kwargs):
        res = await real_worker(req, **kwargs)
        moved = tmp_path / "ws_orig"
        workspace.rename(moved)
        workspace.symlink_to(decoy)
        return res

    monkeypatch.setattr(draw_sdk_mod, "run_scalable_worker", _swap_workspace_after_worker)

    out = await run_code(
        code='r = await stimma.draw.render("card.py")\nprint(json.dumps({"id": r.media_id}))',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    media_id = json.JSONDecoder().raw_decode(out.lstrip())[0]["id"]
    media_row = await session.get(MediaItem, media_id)
    assert media_row is not None
    with Image.open(media_row.file_path) as saved_img:
        assert saved_img.convert("RGB").getpixel((10, 10)) == (0, 0xCC, 0x44)


@pytest.mark.asyncio
async def test_draw_sdk_closes_root_fd_when_png_reservation_fails(
    session, test_chat, tmp_path, monkeypatch
):
    """Round 5 S17: a failure inside _reserve_unique_workspace_png still closes root_fd."""
    import os

    import agent.v2.draw_sdk as draw_sdk_mod

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "card.py").write_text(
        'import doodla as dd\n@dd.program(size=(64, 64))\ndef card(p):\n    p.background("#111111")\n',
        encoding="utf-8",
    )

    opened_fds: list[int] = []
    closed_fds: list[int] = []
    real_open = draw_sdk_mod.open_confined_root_fd
    real_close = os.close

    def _track_open(path):
        fd = real_open(path)
        opened_fds.append(fd)
        return fd

    def _track_close(fd):
        closed_fds.append(fd)
        return real_close(fd)

    def _fail_reserve(*args, **kwargs):
        raise RuntimeError("reservation exhausted")

    monkeypatch.setattr(draw_sdk_mod, "open_confined_root_fd", _track_open)
    monkeypatch.setattr(draw_sdk_mod.os, "close", _track_close)
    monkeypatch.setattr(draw_sdk_mod, "_reserve_unique_workspace_png", _fail_reserve)

    out = await run_code(
        code='await stimma.draw.render("card.py")',
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "reservation exhausted" in out
    assert len(opened_fds) == 1
    assert opened_fds[0] in closed_fds


@pytest.mark.asyncio
async def test_draw_sdk_help_lists_families_ops_and_signatures(session, test_chat, tmp_path):
    """stimma.draw.help() exposes public doodla op docs and Python wrapper signatures inside run_code."""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    code = """\
overview = stimma.draw.help()
assert "smoke:" in overview
assert "growth:" in overview
assert "text:" in overview

smoke_doc = stimma.draw.help("smoke")
assert "smoke  [smoke material]" in smoke_doc
assert "Signature: p.smoke(" in smoke_doc
assert "mask=None" in smoke_doc
assert "amount=1.0" in smoke_doc
assert "Parameters:" in smoke_doc
assert "sources" in smoke_doc
assert "Related in 'smoke':" in smoke_doc
assert "smoke_area" in smoke_doc
assert "doodla.help(" not in smoke_doc

smoke_area_doc = stimma.draw.help("smoke_area")
assert "Signature: dd.smoke_area(" in smoke_area_doc

noise_doc = stimma.draw.help("noise")
assert "Signature: dd.noise(" in noise_doc
assert "Signature: p.noise(" not in noise_doc

fluid_drop_doc = stimma.draw.help("fluid.drop")
assert "Signature: fluid.drop(" in fluid_drop_doc

growth_doc = stimma.draw.help("growth")
assert "growth family" in growth_doc
assert "reaction_diffusion" in growth_doc

smoke_fam = stimma.draw.help("family:smoke")
assert "smoke family" in smoke_fam
assert "smoke_area" in smoke_fam

assert "bubbles:" in overview
bubble_doc = stimma.draw.help("bubble")
assert "Signature: p.bubble(" in bubble_doc
assert "Signature: dd.bubble_path(" in bubble_doc
assert "thought" in bubble_doc
assert stimma.draw.help("bubbles") == bubble_doc
assert stimma.draw.help("family:bubbles") == bubble_doc

conventions = stimma.draw.help("conventions")
assert "center=(x, y)" in conventions and "font_size=" in conventions
assert "doodla.help(" not in conventions
assert 'stimma.draw.help("conventions")' in overview

miss = stimma.draw.help("smok")
assert "Unknown drawing topic" in miss
assert "Families:" in miss
print("HELP_OK")
"""
    out = await run_code(
        code=code,
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "HELP_OK" in out
    assert "Error" not in out





@pytest.mark.asyncio
async def test_draw_sdk_named_palettes_render_rerender_fetch_and_media_info(session, test_chat, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "duo.py").write_text(
        "import doodla as dd\n\n"
        "@dd.program(size=(120, 80))\n"
        'def duo(p, ground: dd.Color = "#112233", ink: dd.Color = "#ffeedd", title: str = "HI"):\n'
        "    p.background(ground)\n"
        "    p.fill(ink)\n"
        "    p.rect(0, 0, 10, 10)\n",
        encoding="utf-8",
    )
    palettes = [
        {"name": "Night", "colors": {"ground": "#112233", "ink": "#FFEEDD"}},
        {"name": "Paper", "colors": {"ground": "#f4efe6", "ink": "#222222"}},
    ]
    out = await run_code(
        code=(
            f"r = await stimma.draw.render('duo.py', palettes={palettes!r})\n"
            "r2 = await stimma.draw.rerender(r, props={'title': 'AGAIN'})\n"
            "r3 = await stimma.draw.rerender(r2, palettes=[])\n"
            "f = await stimma.draw.fetch(r2, dest='duo_copy.py')\n"
            "print(json.dumps({'r': r.media_id, 'r2': r2.media_id, 'r3': r3.media_id, 'palettes': f['palettes'], 'palette': f['palette']}))"
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    data = json.JSONDecoder().raw_decode(out.lstrip())[0]
    expected = [
        {"name": "Night", "colors": {"ground": "#112233", "ink": "#ffeedd"}},
        {"name": "Paper", "colors": {"ground": "#f4efe6", "ink": "#222222"}},
    ]
    assert data["palettes"] == expected
    assert data["palette"] is None

    info = await build_media_info(session, data["r"])
    assert info["scalable_image"]["palettes"] == expected
    info3 = await build_media_info(session, data["r3"])
    assert info3["scalable_image"]["palettes"] == []

    bad = await run_code(
        code="await stimma.draw.render('duo.py', palettes=[{'name': 'Odd', 'colors': {'title': '#000000'}}])",
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "not a color prop" in bad
    assert "ground" in bad and "ink" in bad


@pytest.mark.asyncio
async def test_draw_sdk_show_revises_survives_live_display_flush(session, test_chat, tmp_path):
    """Live display flushes mid-run must use the run's own database engine, not the global registry."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "poster.py").write_text(POSTER_SOURCE, encoding="utf-8")

    receipt1 = await run_code(
        code=(
            'first = await stimma.draw.render("poster.py", {"title": "V1"})\n'
            'stimma.show(first, role="final")\n'
            'print(json.dumps({"media_id": first.media_id}))\n'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    first_id = json.JSONDecoder().raw_decode(receipt1.lstrip())[0]["media_id"]
    rev = await session.scalar(
        select(AssetRevision).where(AssetRevision.primary_media_id == first_id)
    )
    assert rev is not None

    # Sleep past the 0.5s live-display flush interval after stimma.show(..., revises=...)
    # so _flush_display_live drains the pending show while run_code is still active.
    receipt2 = await run_code(
        code=(
            "import asyncio\n"
            f'second = await stimma.draw.rerender(asset_id={rev.asset_id}, props={{"title": "V2"}})\n'
            f'stimma.show(second, role="final", revises={rev.asset_id})\n'
            "await asyncio.sleep(0.7)\n"
            'print(json.dumps({"media_id": second.media_id}))\n'
        ),
        session=session,
        chat_id=test_chat.id,
        workspace_dir=workspace,
    )
    assert "[show] Error:" not in receipt2
    revs = (await session.scalars(
        select(AssetRevision).where(AssetRevision.asset_id == rev.asset_id)
    )).all()
    assert len(revs) == 2

