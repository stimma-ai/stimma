"""Print-shop PDFs: page at trim plus bleed, crop marks, trim and bleed boxes."""

from __future__ import annotations

import hashlib

import numpy as np
import pypdfium2 as pdfium
import pytest
from PIL import Image

import print_shop
from print_shop import MARK_GAP_PT, MARK_LENGTH_PT, PrintShopError, Sheet
from scalable_image_bundle import attach_scalable_source
from scalable_image_worker import run_scalable_worker
from storage_service import stage_managed_media
from tests.helpers.media import create_media_item

NAVY = (29, 53, 87)
CREAM = (240, 230, 200)

CARD_PROGRAM = '''\
import doodla as dd

@dd.program(size=("3.5in", "2in"))
def card(p, name: str = "Ada Lovelace"):
    p.background(29, 53, 87)
    p.fill(240, 230, 200)
    p.text(name, x=24, y=60, font="Inter", font_size=18)
'''

LAYOUT_HTML = (
    '<html data-stimma-width="336" data-stimma-height="192"><body>'
    '<div style="background:#c33;color:white;padding:24px">Card</div></body></html>'
)


def _boxes(data: bytes) -> dict[str, tuple[float, ...]]:
    pdf = pdfium.PdfDocument(data)
    page = pdf[0]
    out = {
        "media": tuple(round(v, 3) for v in page.get_mediabox()),
        "bleed": tuple(round(v, 3) for v in page.get_bleedbox()),
        "trim": tuple(round(v, 3) for v in page.get_trimbox()),
    }
    pdf.close()
    return out


def _raster(data: bytes, dpi: float = 288) -> np.ndarray:
    """The page at ``dpi`` (4 px per point at 288), RGB, top row first."""
    pdf = pdfium.PdfDocument(data)
    bitmap = pdf[0].render(scale=dpi / 72)
    img = np.asarray(bitmap.to_pil().convert("RGB")).astype(int)
    pdf.close()
    return img


def _at(img: np.ndarray, x_pt: float, y_pt: float, page_h: float, k: float = 4.0) -> np.ndarray:
    """The pixel at PDF point (x, y), measured from the bottom-left."""
    return img[int((page_h - y_pt) * k), int(x_pt * k)]


def _card_raster(bleed_px: int = 38) -> Image.Image:
    a = np.zeros((600 + 2 * bleed_px, 1050 + 2 * bleed_px, 3), np.uint8)
    a[:] = NAVY
    a[bleed_px:-bleed_px, bleed_px:-bleed_px] = CREAM
    return Image.fromarray(a)


def test_sheet_geometry_and_crop_marks():
    sheet = Sheet(252.0, 144.0, 9.0, True)
    assert sheet.trim_box == (36.0, 36.0, 288.0, 180.0)
    assert sheet.bleed_box == (27.0, 27.0, 297.0, 189.0)
    assert (sheet.page_w, sheet.page_h) == (324.0, 216.0)
    lines = sheet.crop_marks_lines()
    assert len(lines) == 8
    # Every mark continues a trim line and stays outside the bleed.
    for x0, y0, x1, y1 in lines:
        if y0 == y1:
            assert y0 in (36.0, 180.0)
            assert max(x0, x1) <= 27.0 - MARK_GAP_PT or min(x0, x1) >= 297.0 + MARK_GAP_PT
            assert abs(x1 - x0) == MARK_LENGTH_PT
        else:
            assert x0 == x1 and x0 in (36.0, 288.0)
            assert max(y0, y1) <= 27.0 - MARK_GAP_PT or min(y0, y1) >= 189.0 + MARK_GAP_PT
    assert Sheet(252.0, 144.0, 9.0, False).page_w == 270.0


def test_raster_pdf_page_boxes_bleed_and_marks():
    data = print_shop.raster_pdf(_card_raster(), trim_px=(38, 38, 1050, 600), trim_in=(3.5, 2.0), dpi=300)
    assert _boxes(data) == {
        "media": (0.0, 0.0, 324.0, 216.0),
        "bleed": (27.0, 27.0, 297.0, 189.0),
        "trim": (36.0, 36.0, 288.0, 180.0),
    }
    img = _raster(data)
    h = 216.0
    # The art: cream inside the trim, navy across the bleed right to its edge.
    assert tuple(_at(img, 162, 108, h)) == CREAM
    assert np.abs(_at(img, 27.5, 108, h) - NAVY).max() <= 2
    assert np.abs(_at(img, 162, 188.5, h) - NAVY).max() <= 2
    # Outside the bleed: white paper, except the crop marks on the trim lines.
    assert tuple(_at(img, 20, 108, h)) == (255, 255, 255)
    mark = _at(img, 36, 189 + MARK_GAP_PT + MARK_LENGTH_PT / 2, h)
    assert mark.max() < 200  # a hairline on the left trim line, above the bleed
    assert tuple(_at(img, 40, 189 + MARK_GAP_PT + MARK_LENGTH_PT / 2, h)) == (255, 255, 255)
    assert _at(img, 27 - MARK_GAP_PT - MARK_LENGTH_PT / 2, 180, h).max() < 200
    assert tuple(_at(img, 27 - MARK_GAP_PT / 2, 180, h)) == (255, 255, 255)  # the gap


def test_raster_pdf_without_marks_or_bleed():
    data = print_shop.raster_pdf(_card_raster(), trim_px=(38, 38, 1050, 600), trim_in=(3.5, 2.0), dpi=300,
                                 crop_marks=False)
    assert _boxes(data)["media"] == (0.0, 0.0, 270.0, 162.0)
    flat = print_shop.raster_pdf(_card_raster(), trim_px=(38, 38, 1050, 600), trim_in=(3.5, 2.0), dpi=300,
                                 bleed_in=0, crop_marks=False)
    assert _boxes(flat)["media"] == (0.0, 0.0, 252.0, 144.0)
    with pytest.raises(PrintShopError, match="bleed"):
        print_shop.raster_pdf(_card_raster(10), trim_px=(10, 10, 1050, 600), trim_in=(3.5, 2.0), dpi=300)
    with pytest.raises(PrintShopError, match="Bleed"):
        print_shop.raster_pdf(_card_raster(), trim_px=(38, 38, 1050, 600), trim_in=(3.5, 2.0), dpi=300,
                              bleed_in=2)


def test_a_metric_bleed_fills_its_box_exactly():
    # 3 mm is 35.4 px at 300 dpi: the art must reach the bleed box and stop there.
    bleed_in = 3 / 25.4
    data = print_shop.raster_pdf(_card_raster(36), trim_px=(36, 36, 1050, 600), trim_in=(3.5, 2.0), dpi=300,
                                 bleed_in=bleed_in)
    b = bleed_in * 72
    x0, y0, x1, y1 = _boxes(data)["bleed"]
    assert _boxes(data)["trim"][0] - x0 == pytest.approx(b, abs=0.01)
    img = _raster(data, dpi=1152)  # 16 px per point
    h = _boxes(data)["media"][3]
    assert np.abs(_at(img, x0 + 0.08, 108, h, 16) - NAVY).max() <= 3
    assert tuple(_at(img, x0 - 0.1, 108, h, 16)) == (255, 255, 255)
    assert np.abs(_at(img, 162, y1 - 0.08, h, 16) - NAVY).max() <= 3
    assert tuple(_at(img, 162, y1 + 0.1, h, 16)) == (255, 255, 255)


def test_vector_pdf_keeps_the_page_and_extends_its_edge():
    from print_shop_export import render_layout_pdf  # noqa: F401 - the same renderer the export uses
    from weasyprint import HTML

    source = HTML(string='<html><style>@page{size:336px 192px;margin:0}body{margin:0;background:#c33}'
                         '</style><body><p style="color:white;margin:24px">Card</p></body></html>').write_pdf()
    data = print_shop.vector_pdf(source)
    assert _boxes(data)["trim"] == (36.0, 36.0, 288.0, 180.0)
    img = _raster(data)
    h = 216.0
    red = np.array((204, 51, 51))
    # The bleed repeats the page's red edge, with no seam where the page meets it.
    for x in np.linspace(27.3, 296.7, 60):
        assert np.abs(_at(img, x, 27.3, h) - red).max() <= 3
        assert np.abs(_at(img, x, 108, h) - red).max() <= 3 or 50 < x < 120
    for y in np.linspace(27.3, 188.7, 40):
        assert np.abs(_at(img, 296.7, y, h) - red).max() <= 3
        assert np.abs(_at(img, 287.9, y, h) - red).max() <= 3
    # The page stays vector: its text is still text.
    pdf = pdfium.PdfDocument(data)
    assert "Card" in pdf[0].get_textpage().get_text_range()
    pdf.close()


@pytest.mark.asyncio
async def test_layout_print_shop_export(client, db_session, tmp_path):
    bundle = tmp_path / "card.stimmalayout"
    bundle.mkdir()
    (bundle / "index.html").write_text(LAYOUT_HTML)
    async with db_session() as session:
        item = await create_media_item(session, file_path=bundle, file_hash="layout-card",
                                       file_format="stimmalayout", width=336, height=192)
        await session.commit()
        media_id = item.id

    resp = await client.post(f"/api/media/{media_id}/layout-export",
                             json={"format": "print-pdf", "bleed": 3 / 25.4})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/pdf"
    assert 'card-print.pdf' in resp.headers["content-disposition"]
    assert resp.headers["X-Export-Trim"] == "3.5x2in"
    boxes = _boxes(resp.content)
    bleed = 3 / 25.4 * 72
    assert boxes["trim"][2] - boxes["trim"][0] == pytest.approx(252.0, abs=0.01)
    assert boxes["trim"][0] - boxes["bleed"][0] == pytest.approx(bleed, abs=0.01)

    bad = await client.post(f"/api/media/{media_id}/layout-export", json={"format": "print-pdf", "bleed": 3})
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_print_print_shop_export(client, db_session, tmp_path):
    render_path = tmp_path / "card.png"
    worker_res = await run_scalable_worker({
        "mode": "render", "program_source": CARD_PROGRAM, "filename": "card.py", "output_path": str(render_path),
    })
    async with db_session() as session:
        item = await create_media_item(session, file_path=render_path,
                                       file_hash=hashlib.sha256(render_path.read_bytes()).hexdigest(),
                                       width=worker_res["width"], height=worker_res["height"])
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(session, media=item, profile_id="default", program_source=CARD_PROGRAM,
                                     filename="card.py", worker_result=worker_res, pinned_media={}, font_files=[])
        await session.commit()
        media_id = item.id

    resp = await client.post(f"/api/media/{media_id}/scalable-export",
                             json={"format": "print-pdf", "dpi": 300})
    assert resp.status_code == 200, resp.text
    assert resp.headers["X-Export-Trim"] == "3.5x2in"
    assert resp.headers["X-Export-Bleed"] == "0.125in"
    assert _boxes(resp.content) == {
        "media": (0.0, 0.0, 324.0, 216.0),
        "bleed": (27.0, 27.0, 297.0, 189.0),
        "trim": (36.0, 36.0, 288.0, 180.0),
    }
    img = _raster(resp.content)
    # The program's background runs out to the bleed edge.
    assert np.abs(_at(img, 27.5, 108, 216.0) - NAVY).max() <= 3
    assert np.abs(_at(img, 296.5, 188.5, 216.0) - NAVY).max() <= 3
    # The page holds the 300 dpi render itself (1126 x 676 px with its bleed).
    pdf = pdfium.PdfDocument(resp.content)
    images = [o for o in pdf[0].get_objects() if o.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE]
    assert len(images) == 1
    assert images[0].get_px_size() == (1126, 676)
    pdf.close()


@pytest.mark.asyncio
async def test_print_shop_needs_a_physical_print(client, db_session, tmp_path):
    program = 'import doodla as dd\n\n@dd.program(size=(400, 200))\ndef b(p):\n    p.background(0)\n'
    render_path = tmp_path / "b.png"
    worker_res = await run_scalable_worker({
        "mode": "render", "program_source": program, "filename": "b.py", "output_path": str(render_path),
    })
    async with db_session() as session:
        item = await create_media_item(session, file_path=render_path,
                                       file_hash=hashlib.sha256(render_path.read_bytes()).hexdigest())
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(session, media=item, profile_id="default", program_source=program,
                                     filename="b.py", worker_result=worker_res, pinned_media={}, font_files=[])
        await session.commit()
        media_id = item.id
    resp = await client.post(f"/api/media/{media_id}/scalable-export", json={"format": "print-pdf"})
    assert resp.status_code == 400
    assert "physical size" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_agent_exports_a_layout_for_a_print_shop(tmp_path, capsys):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from agent.v2.code_runtime import StimmaSDK
    from database import Base, MediaItem

    bundle = tmp_path / "card.stimmalayout"
    bundle.mkdir()
    (bundle / "index.html").write_text(LAYOUT_HTML)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'sdk.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            session.add(MediaItem(id=7, file_path=str(bundle), file_hash="layout-7", file_size=1,
                                  file_format="stimmalayout", width=336, height=192, megapixels=0.06))
            await session.commit()
            workspace = tmp_path / "ws"
            workspace.mkdir()
            sdk = StimmaSDK(session=session, chat_id=None, workspace_dir=workspace,
                            project_workspace_dir=None, interrupt_checker=lambda: False)
            [path] = await sdk.library.export(7, "print-pdf", crop_marks=False)
            assert path == str(workspace / "card-print.pdf")
            assert _boxes(open(path, "rb").read())["media"] == (0.0, 0.0, 270.0, 162.0)
            assert "3.5 x 2 in trim, 0.125 in bleed" in capsys.readouterr().out
            with pytest.raises(ValueError, match="prints only"):
                await sdk.library.export(7, "print-pdf", dpi=600)
    finally:
        await engine.dispose()


def _bundle(tmp_path, html: str, width: int, height: int | None):
    from flow_runtime.layout_bundle import assemble_index_html

    bundle = tmp_path / "page.stimmalayout"
    bundle.mkdir()
    (bundle / "index.html").write_text(assemble_index_html(html, width=width, height=height))
    return bundle


def test_translucent_layout_art_is_even_up_to_the_bleed(tmp_path):
    from print_shop_export import render_layout_pdf

    bundle = _bundle(tmp_path, '<div style="width:100%;height:100%;background:rgba(0,0,0,0.5)"></div>', 336, 192)
    data = print_shop.vector_pdf(render_layout_pdf(bundle))
    img = _raster(data)
    h = 216.0
    for x in (27.3, 35.5, 36.3, 37, 60, 287.6):  # bleed, both sides of the trim, inside
        assert np.abs(_at(img, x, 108, h) - 128).max() <= 3, x


def test_auto_height_layout_measures_its_content(tmp_path):
    from print_shop_export import render_layout_pdf

    bundle = _bundle(tmp_path, "<p>One</p><p>Two</p><p>Three</p>", 400, None)
    w, h = print_shop.page_size(render_layout_pdf(bundle))
    assert w == pytest.approx(300.0)
    assert 30 < h < 300


def test_a_short_bleed_at_low_dpi_still_covers_the_box():
    # 0.105 in at 72 dpi rounds to 8 px, so each pixel is placed at 0.945 pt and the
    # 9 px of bleed the render has fall short of 9 pt: the edge pixel repeats.
    a = np.zeros((2 + 18, 8 + 18, 3), np.uint8)
    a[:] = NAVY
    data = print_shop.raster_pdf(Image.fromarray(a), trim_px=(9, 9, 8, 2), trim_in=(0.105, 0.03), dpi=72)
    boxes = _boxes(data)
    img = _raster(data, dpi=1152)
    x0, y0, x1, y1 = boxes["bleed"]
    h = boxes["media"][3]
    for x, y in ((x0 + 0.08, (y0 + y1) / 2), (x1 - 0.08, (y0 + y1) / 2), ((x0 + x1) / 2, y1 - 0.08)):
        assert np.abs(_at(img, x, y, h, 16) - NAVY).max() <= 3, (x, y)
