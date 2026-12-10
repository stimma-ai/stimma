"""Print-shop PDFs from library assets: prints and layouts.

The Export dialog and the agent's ``stimma.library.export`` both come here. A
print re-renders through its sandboxed worker past its trim by the bleed; a
layout renders to a vector PDF at its page size. Both then go through
``print_shop`` for the page, the crop marks and the trim and bleed boxes.

PDFium is not thread-safe, so the ``print_shop`` calls run on the event loop
thread, never in worker threads, like every other PDFium use in the app.
"""

from __future__ import annotations

import asyncio
import io
import math
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

import print_shop
from database import MediaItem
from print_shop import PrintShopError

DEFAULT_PRINT_DPI = 300.0
_LAYOUT_RESET_CSS = (
    "body { margin: 0 !important; padding: 0 !important;"
    " display: block !important; position: relative !important;"
    " overflow: hidden !important; }"
    " body > *:first-child { position: absolute !important;"
    " top: 0 !important; left: 0 !important;"
    " width: 100% !important; height: 100% !important;"
    " overflow: hidden !important; }"
)


@dataclass
class PrintShopFile:
    data: bytes
    filename: str
    trim_in: tuple[float, float]
    bleed_in: float
    warnings: list[str] = field(default_factory=list)


def layout_size(html: str) -> tuple[int, int | None]:
    """A layout's page size in CSS pixels from its ``data-stimma-*`` attributes;
    the height is None when the layout grows with its content."""
    width = 800
    height = None
    w_match = re.search(r'data-stimma-width="(\d+)"', html)
    h_match = re.search(r'data-stimma-height="(\d+|auto)"', html)
    if w_match:
        width = int(w_match.group(1))
    if h_match and h_match.group(1) != "auto":
        height = int(h_match.group(1))
    return width, height


def render_layout_pdf(bundle_dir: Path) -> bytes:
    """A layout bundle as a one-page vector PDF at its own size (WeasyPrint)."""
    from weasyprint import CSS, HTML

    html = (bundle_dir / "index.html").read_text(encoding="utf-8")
    width, height = layout_size(html)
    base_url = str(bundle_dir.resolve())
    reset_css = CSS(string=_LAYOUT_RESET_CSS)
    if height is None:
        # Auto height: measure the content on a very tall page, without anything
        # that stretches the page's boxes to fill it.
        measure_css = CSS(string=f"@page {{ size: {width}px 100000px; margin: 0; }}"
                                 " html, body { height: auto !important; min-height: 0 !important; }")
        doc = HTML(string=html, base_url=base_url).render(
            stylesheets=[measure_css], presentational_hints=True,
        )
        page_box = doc.pages[0]._page_box
        content_height = width
        if getattr(page_box, "children", None):
            content_height = math.ceil(page_box.children[0].height)
        height = max(1, content_height)
    # White paper behind the page: translucent art reads the same as on paper, and
    # the page is opaque over the edge pixels that fill its bleed.
    page_css = CSS(string=f"@page {{ size: {width}px {height}px; margin: 0; background: white; }}")
    return HTML(string=html, base_url=base_url).write_pdf(
        stylesheets=[page_css, reset_css], presentational_hints=True,
    )


def _stem(item: MediaItem, fallback: str) -> str:
    name = Path(item.original_filename or item.file_path or fallback).name
    for suffix in (".stimmalayout",):
        name = name.removesuffix(suffix)
    return Path(name).stem or fallback


async def layout_print_pdf(item: MediaItem, *, bleed_in: float | None = None,
                           crop_marks: bool = True) -> PrintShopFile:
    bundle_dir = Path(item.file_path)
    if not (bundle_dir / "index.html").exists():
        raise PrintShopError("This layout has no page to print")
    bleed = print_shop.DEFAULT_BLEED_IN if bleed_in is None else float(bleed_in)
    print_shop.bleed_points(bleed)  # checked before the render
    source = await asyncio.to_thread(render_layout_pdf, bundle_dir)
    data = print_shop.vector_pdf(source, bleed_in=bleed, crop_marks=crop_marks)
    trim = tuple(v / print_shop.POINTS_PER_INCH for v in print_shop.page_size(source))
    return PrintShopFile(data, f"{_stem(item, f'layout-{item.id}')}-print.pdf", trim, bleed)


async def scalable_print_pdf(session: AsyncSession, item: MediaItem, loaded, *, bleed_in: float | None = None,
                             crop_marks: bool = True, dpi: float | None = None) -> PrintShopFile:
    """A print re-rendered past its trim by the bleed at ``dpi`` (300 by default),
    placed on a print-shop page. ``loaded`` is its loaded source bundle."""
    from scalable_image_bundle import merge_scalable_props
    from scalable_image_worker import DEFAULT_EXPORT_TIMEOUT, run_scalable_worker

    bundle = loaded.bundle
    if not bundle.get("physical"):
        raise PrintShopError("Only prints with a physical size (inches or millimeters) export as a press-ready PDF")
    bleed = print_shop.DEFAULT_BLEED_IN if bleed_in is None else float(bleed_in)
    print_shop.bleed_points(bleed)
    dpi = DEFAULT_PRINT_DPI if dpi is None else float(dpi)
    if not (72.0 <= dpi <= 1200.0):
        raise PrintShopError("Resolution must be between 72 and 1200 DPI")
    inch = float(bundle.get("inch") or 72.0)
    trim_in = (float(bundle["document_width"]) / inch, float(bundle["document_height"]) / inch)

    clean_props, staged_images, _ = merge_scalable_props(loaded)
    with tempfile.TemporaryDirectory(prefix="stimma-print-shop-") as tmp_dir:
        tmp_root = Path(tmp_dir).resolve()
        out_path = tmp_root / "print.png"
        resp = await run_scalable_worker(
            {
                "program_source": bundle["program_source"],
                "filename": bundle.get("filename") or "program.py",
                "program_name": bundle.get("program_name"),
                "props": clean_props,
                "staged_images": staged_images,
                "pinned_fonts": loaded.pinned_fonts,
                "seed": bundle.get("seed"),
                "t": bundle.get("t"),
                "dpi": dpi,
                "bleed_in": bleed,
                "format": "png",
                "bits": 8,
                "facts": True,
                "output_path": str(out_path),
                "output_root": str(tmp_root),
            },
            timeout=DEFAULT_EXPORT_TIMEOUT,
        )
        raw = await asyncio.to_thread(out_path.read_bytes)

    with Image.open(io.BytesIO(raw)) as img:
        img.load()
        data = print_shop.raster_pdf(img, trim_px=tuple(resp["trim"]), trim_in=trim_in, dpi=float(resp["dpi"] or dpi),
                                     bleed_in=bleed, crop_marks=crop_marks)
    warnings = [w for w in resp.get("warnings") or [] if "safe margin" in w or "stops at the trim" in w]
    stem = _stem(item, f"print-{item.id}")
    return PrintShopFile(data, f"{stem}-print.pdf", trim_in, bleed, warnings)
