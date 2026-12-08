"""Print-shop PDFs: one page at the trim size plus bleed, with crop marks.

Every printable asset goes through the same step. A print hands it a raster
rendered past its trim by the bleed (the program draws the bleed itself). A layout
hands it a vector PDF page at the trim size; its bleed repeats the page's edge
pixels behind the page. The step places the art, draws crop marks outside the
bleed, and records the trim and bleed boxes so prepress tools find them.

Colors stay RGB. Units are PDF points (72 per inch) unless a name says otherwise.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass

import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image

POINTS_PER_INCH = 72.0
#: Default bleed and safe margin: an eighth of an inch (about 3 mm).
DEFAULT_BLEED_IN = 0.125
#: Largest bleed the step accepts.
MAX_BLEED_IN = 1.0
#: Crop marks: a hairline this long, starting this far outside the bleed.
MARK_LENGTH_PT = 18.0
MARK_GAP_PT = 3.0
MARK_WIDTH_PT = 0.25
#: Paper left outside the crop marks.
MARK_MARGIN_PT = 6.0
#: Resolution of the repeated edge that fills a layout's bleed.
EDGE_DPI = 300.0
#: Pixels of the page kept under its own edge in a layout's bleed backdrop: enough
#: to hide the antialiased seam, too few to show through translucent art.
EDGE_OVERLAP_PX = 2
#: Largest page side the step accepts, in inches.
MAX_PAGE_IN = 120.0
#: Most pixels a layout page is rendered at to find its edge; big pages use fewer dpi.
EDGE_MAX_PIXELS = 25_000_000


class PrintShopError(ValueError):
    """The art cannot be made into a print-shop PDF as asked."""


@dataclass(frozen=True)
class Sheet:
    """Where things sit on the page, in points from the bottom-left corner."""

    trim_w: float
    trim_h: float
    bleed: float
    crop_marks: bool

    @property
    def slug(self) -> float:
        """Room around the bleed for the crop marks (none without them)."""
        return MARK_GAP_PT + MARK_LENGTH_PT + MARK_MARGIN_PT if self.crop_marks else 0.0

    @property
    def trim_x(self) -> float:
        return self.slug + self.bleed

    trim_y = trim_x

    @property
    def page_w(self) -> float:
        return self.trim_w + 2 * (self.bleed + self.slug)

    @property
    def page_h(self) -> float:
        return self.trim_h + 2 * (self.bleed + self.slug)

    @property
    def trim_box(self) -> tuple[float, float, float, float]:
        """``(left, bottom, right, top)``."""
        return (self.trim_x, self.trim_y, self.trim_x + self.trim_w, self.trim_y + self.trim_h)

    @property
    def bleed_box(self) -> tuple[float, float, float, float]:
        b = self.bleed
        x0, y0, x1, y1 = self.trim_box
        return (x0 - b, y0 - b, x1 + b, y1 + b)

    def crop_marks_lines(self) -> list[tuple[float, float, float, float]]:
        """Eight hairlines, two per corner, continuing the trim lines outside the
        bleed: ``(x0, y0, x1, y1)``."""
        x0, y0, x1, y1 = self.trim_box
        near = self.bleed + MARK_GAP_PT
        far = near + MARK_LENGTH_PT
        lines = []
        for x, sx in ((x0, -1), (x1, 1)):
            for y, sy in ((y0, -1), (y1, 1)):
                lines.append((x + sx * near, y, x + sx * far, y))  # along the horizontal trim line
                lines.append((x, y + sy * near, x, y + sy * far))  # along the vertical trim line
        return lines


def bleed_points(bleed_in: float | None) -> float:
    """A bleed in inches (None for the default) as points, checked."""
    b = DEFAULT_BLEED_IN if bleed_in is None else float(bleed_in)
    if not (0.0 <= b <= MAX_BLEED_IN) or math.isnan(b):
        raise PrintShopError(f"Bleed must be between 0 and {MAX_BLEED_IN:g} in")
    return b * POINTS_PER_INCH


def _flatten(img: Image.Image) -> Image.Image:
    """RGB on white paper: print shops print what is on the page, not transparency."""
    if img.mode == "RGB":
        return img
    rgba = img.convert("RGBA")
    paper = Image.new("RGB", rgba.size, (255, 255, 255))
    paper.paste(rgba, mask=rgba.getchannel("A"))
    return paper


def _place_image(pdf: pdfium.PdfDocument, page: pdfium.PdfPage, img: Image.Image,
                 x: float, y: float, w: float, h: float) -> None:
    obj = pdfium.PdfImage.new(pdf)
    bitmap = pdfium.PdfBitmap.from_pil(_flatten(img))
    try:
        obj.set_bitmap(bitmap)  # stored losslessly (Flate)
    finally:
        bitmap.close()
    obj.set_matrix(pdfium.PdfMatrix().scale(w, h).translate(x, y))
    page.insert_obj(obj)


def _draw_lines(page: pdfium.PdfPage, lines: list[tuple[float, float, float, float]]) -> None:
    for x0, y0, x1, y1 in lines:
        path = pdfium_c.FPDFPageObj_CreateNewPath(x0, y0)
        pdfium_c.FPDFPath_LineTo(path, x1, y1)
        pdfium_c.FPDFPageObj_SetStrokeColor(path, 0, 0, 0, 255)
        pdfium_c.FPDFPageObj_SetStrokeWidth(path, MARK_WIDTH_PT)
        pdfium_c.FPDFPath_SetDrawMode(path, pdfium_c.FPDF_FILLMODE_NONE, True)
        pdfium_c.FPDFPage_InsertObject(page.raw, path)


def _paper_outside_bleed(page: pdfium.PdfPage, sheet: Sheet) -> None:
    """White paper over everything outside the bleed box, so art that overshoots it
    by a fraction of a pixel ends exactly at the box."""
    x0, y0, x1, y1 = sheet.bleed_box
    for x, y, w, h in ((0, 0, sheet.page_w, y0), (0, y1, sheet.page_w, sheet.page_h - y1),
                       (0, y0, x0, y1 - y0), (x1, y0, sheet.page_w - x1, y1 - y0)):
        rect = pdfium_c.FPDFPageObj_CreateNewRect(x, y, w, h)
        pdfium_c.FPDFPageObj_SetFillColor(rect, 255, 255, 255, 255)
        pdfium_c.FPDFPath_SetDrawMode(rect, pdfium_c.FPDF_FILLMODE_WINDING, False)
        pdfium_c.FPDFPage_InsertObject(page.raw, rect)


def _finish(pdf: pdfium.PdfDocument, page: pdfium.PdfPage, sheet: Sheet) -> bytes:
    if sheet.crop_marks:
        _paper_outside_bleed(page, sheet)
        _draw_lines(page, sheet.crop_marks_lines())
    page.gen_content()
    page.set_mediabox(0, 0, sheet.page_w, sheet.page_h)
    page.set_cropbox(0, 0, sheet.page_w, sheet.page_h)
    page.set_bleedbox(*sheet.bleed_box)
    page.set_trimbox(*sheet.trim_box)
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def raster_pdf(img: Image.Image, *, trim_px: tuple[int, int, int, int], trim_in: tuple[float, float],
               dpi: float, bleed_in: float | None = None, crop_marks: bool = True) -> bytes:
    """A print-shop PDF from a raster rendered past its trim.

    ``trim_px`` is the finished piece inside ``img`` as ``(x, y, w, h)`` pixels; the
    pixels around it are the bleed the program drew. ``trim_in`` is the finished
    size in inches. The page keeps ``bleed_in`` of those pixels (the default 0.125
    in), which the render must cover."""
    bleed = bleed_points(bleed_in)
    tx, ty, tw, th = trim_px
    if tw <= 0 or th <= 0:
        raise PrintShopError("The print has no trim area")
    sheet = Sheet(trim_in[0] * POINTS_PER_INCH, trim_in[1] * POINTS_PER_INCH, bleed, crop_marks)
    sx, sy = sheet.trim_w / tw, sheet.trim_h / th  # points per pixel, exact at the trim
    # Enough pixels to cover the bleed box at the scale they are placed at.
    kx, ky = (int(math.ceil(bleed / scale - 1e-6)) for scale in (sx, sy))
    have = min(tx, ty, img.width - tx - tw, img.height - ty - th)
    if max(kx, ky) > have + 2:
        raise PrintShopError(f"The render has {have} px of bleed; {max(kx, ky)} px are needed")
    # A pixel or two short (pixel rounding) repeats the outermost pixels.
    a = np.asarray(_flatten(img))
    pad = max(0, kx - have, ky - have)
    if pad:
        a = np.pad(a, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
    x0, y0 = tx + pad - kx, ty + pad - ky
    art = Image.fromarray(np.ascontiguousarray(a[y0:y0 + th + 2 * ky, x0:x0 + tw + 2 * kx]))
    pdf = pdfium.PdfDocument.new()
    page = pdf.new_page(sheet.page_w, sheet.page_h)
    _place_image(pdf, page, art, sheet.trim_x - kx * sx, sheet.trim_y - ky * sy, art.width * sx, art.height * sy)
    return _finish(pdf, page, sheet)


def edge_backdrop(page_img: Image.Image, bleed_px: int) -> Image.Image:
    """The page's edge pixels repeated outward by ``bleed_px`` on every side, white
    well inside where the page itself goes: what shows in the bleed around a layout."""
    a = np.asarray(_flatten(page_img))
    ext = np.pad(a, ((bleed_px, bleed_px), (bleed_px, bleed_px), (0, 0)), mode="edge")
    # Under the page's antialiased edge keep its real pixels, so no seam shows.
    inner = bleed_px + EDGE_OVERLAP_PX
    if bleed_px and ext.shape[0] > 2 * inner and ext.shape[1] > 2 * inner:
        ext[inner:-inner, inner:-inner] = 255
    return Image.fromarray(np.ascontiguousarray(ext))


def page_size(source: bytes) -> tuple[float, float]:
    """The first page's size in points."""
    src = pdfium.PdfDocument(source)
    try:
        left, bottom, right, top = src[0].get_cropbox()
        return (right - left, top - bottom)
    finally:
        src.close()


def vector_pdf(source: bytes, *, bleed_in: float | None = None, crop_marks: bool = True,
               edge_dpi: float = EDGE_DPI) -> bytes:
    """A print-shop PDF from the first page of a vector PDF at the trim size.

    The page stays vector. Its bleed repeats the page's outermost pixels, rendered at
    ``edge_dpi``, behind it: a background color carries on past the cut, and a
    picture that touches the edge is stretched outward."""
    bleed = bleed_points(bleed_in)
    src = pdfium.PdfDocument(source)
    try:
        if len(src) < 1:
            raise PrintShopError("The layout has no pages")
        src_page = src[0]
        left, bottom, right, top = src_page.get_cropbox()
        if max(right - left, top - bottom) > MAX_PAGE_IN * POINTS_PER_INCH:
            raise PrintShopError(f"The page is larger than {MAX_PAGE_IN:g} in")
        sheet = Sheet(right - left, top - bottom, bleed, crop_marks)
        pdf = pdfium.PdfDocument.new()
        page = pdf.new_page(sheet.page_w, sheet.page_h)
        if bleed > 0:
            area_in = sheet.trim_w * sheet.trim_h / POINTS_PER_INCH ** 2
            scale = min(edge_dpi, math.sqrt(EDGE_MAX_PIXELS / area_in)) / POINTS_PER_INCH
            bitmap = src_page.render(scale=scale)
            try:
                edges = bitmap.to_pil()
            finally:
                bitmap.close()
            # Exact at the trim: the page's pixels map onto its points, and enough of
            # them (at the scale they land at) to cover the bleed box.
            px_w, px_h = sheet.trim_w / edges.width, sheet.trim_h / edges.height
            bpx = max(1, int(math.ceil(bleed / min(px_w, px_h) - 1e-6)))
            backdrop = edge_backdrop(edges, bpx)
            _place_image(pdf, page, backdrop, sheet.trim_x - bpx * px_w, sheet.trim_y - bpx * px_h,
                         backdrop.width * px_w, backdrop.height * px_h)
        xobject = src.page_as_xobject(0, pdf)
        art = xobject.as_pageobject()
        art.transform(pdfium.PdfMatrix().translate(sheet.trim_x - left, sheet.trim_y - bottom))
        page.insert_obj(art)
        return _finish(pdf, page, sheet)
    finally:
        src.close()
