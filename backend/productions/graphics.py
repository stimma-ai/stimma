"""The one place video graphics meet doodla: laying words out and drawing them.

Everything else in productions speaks in plain dicts (a text item's words, style and place) and
pixels. This adapter turns those into doodla calls, so a faster doodla path (a warm frame session,
raw frames, many frames at once) drops in here and nowhere else.

Two calls:

* ``layout(spec, width, height)``: where the words go in the frame, line by line and run by run,
  and the rect the element draws in (the words plus what its outline, shadow and glow reach).
  Fast, because the editor needs it on every change.
* ``draw(spec, lay, scale, path)``: the element drawn into its own rect, at ``scale`` times the
  frame's size, written to ``path`` as a PNG with straight alpha.

A spec is ``{"text", "style", "font_size", "align", "kind", "position"}``: ``style`` is a full
style from ``looks.style_of``, ``font_size`` is in output pixels, ``kind`` is the text's style
("title", "caption", "label") and ``position`` the center of the words as fractions of the frame,
or None for where ``kind`` puts them.
"""

from __future__ import annotations

import math
import os
import threading
from functools import lru_cache
from pathlib import Path

try:
    from productions import looks
except ImportError:  # imported beside program.py
    import looks  # type: ignore

# Part of every frame's key: a change here that moves a pixel must bump it.
ENGINE_VERSION = 1
FONTS_DIR = Path(__file__).resolve().parent.parent / "render_fonts"
MARGIN_X = 0.06       # of the frame width, on each side
CAPTION_BOTTOM = 0.08  # caption block's bottom edge above the frame bottom, of the frame height
LABEL_TOP = 0.06      # label block's top edge, of the frame height

_fonts_lock = threading.Lock()
_fonts_ready = False


def _dd():
    """doodla, with the app's fonts registered once per process."""
    global _fonts_ready
    import doodla as dd

    if not _fonts_ready:
        with _fonts_lock:
            if not _fonts_ready:
                if FONTS_DIR.is_dir():
                    dd.register_fonts(str(FONTS_DIR))
                _fonts_ready = True
    return dd


FONT_NAMES_ROW = 48


def font_names(path: Path) -> None:
    """A PNG of every font's name set in itself, white, one row of FONT_NAMES_ROW pixels each."""
    dd = _dd()
    fams = list(looks.FONTS)
    row = FONT_NAMES_ROW
    c = dd.Canvas(row * 9, row * len(fams))
    c.fill("#FFFFFF")
    c.no_stroke()
    for n, fam in enumerate(fams):
        lo, hi = looks.FONTS[fam][1]
        c.text_font(_font(fam, looks.font_weight(fam, 500), False), row * 0.55)
        c.text(fam, row * 0.1, n * row + row * 0.68)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.png")
    c.save(str(tmp))
    os.replace(tmp, path)


def installed_families() -> set[str]:
    return {str(f.get("family")) for f in _dd().fonts()}


@lru_cache(maxsize=256)
def _font(family: str, weight: int, italic: bool):
    dd = _dd()
    return dd.font(family, weight=float(weight), style="italic" if italic else "normal")


def _measure(text: str, family: str, weight: int, italic: bool, size: float, tracking: int) -> dict:
    return _dd().text_layout(text, 0, 0, font=_font(family, weight, italic), font_size=size, tracking=tracking,
                             glyphs=False)


@lru_cache(maxsize=4096)
def _advance(text: str, family: str, weight: int, italic: bool, size: float, tracking: int) -> float:
    """How far the pen moves over `text`, trailing spaces included."""
    body = text.rstrip(" ")
    trail = len(text) - len(body)
    w = _measure(body, family, weight, italic, size, tracking)["lines"][0]["width"] if body else 0.0
    if trail:
        w += trail * _space(family, weight, italic, size, tracking)
    return float(w)


@lru_cache(maxsize=256)
def _space(family: str, weight: int, italic: bool, size: float, tracking: int) -> float:
    a = _measure("x x", family, weight, italic, size, tracking)["lines"][0]["width"]
    b = _measure("xx", family, weight, italic, size, tracking)["lines"][0]["width"]
    return max(0.0, float(a - b))


def _words(spec: dict) -> str:
    text = str(spec.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
    return text.upper() if spec["style"].get("caps") else text


def _lines(text: str, style: dict, size: float, max_width: float, align: str) -> list[dict]:
    """doodla's line breaks for the block, as alike in length as they can be."""
    dd = _dd()
    font = _font(style["font"], style["weight"], style["italic"])
    leading = f"{style['line_height'] * 100:.2f}%"

    def at(width):
        return dd.text_layout(text, 0, 0, width=width, align=align, valign="top", leading=leading, font=font,
                              font_size=size, tracking=style["tracking"], glyphs=False)

    best = at(max_width)
    n = len(best["lines"])
    if n > 1 and not best["overflow"]:
        # The narrowest box that keeps the same number of lines: no last word alone on its line.
        low, high = max_width / n * 0.8, max_width
        while high - low > size * 0.1:
            mid = (low + high) / 2
            trial = at(mid)
            words = " ".join(line["text"] for line in trial["lines"]).split()
            if len(trial["lines"]) == n and words == text.split():
                best, high = trial, mid
            else:
                low = mid
    return best["lines"], best


def _emphasis_spans(text: str, emphasis: list[dict]) -> list[tuple[int, int, int]]:
    """(start, end, which) for every place each emphasized phrase appears, earliest first, no overlaps."""
    low = text.lower()
    spans = []
    for n, e in enumerate(emphasis):
        words = e["words"].lower()
        if not words:
            continue
        i = low.find(words)
        while i >= 0:
            spans.append((i, i + len(words), n))
            i = low.find(words, i + len(words))
    spans.sort()
    out, end = [], -1
    for s in spans:
        if s[0] >= end:
            out.append(s)
            end = s[1]
    return out


def _run_style(style: dict, e: dict | None) -> tuple[str, int, bool]:
    if not e:
        return style["font"], style["weight"], style["italic"]
    family = e.get("font") or style["font"]
    return family, looks.font_weight(family, e.get("weight", style["weight"])), e.get("italic", style["italic"])


def layout(spec: dict, width: int, height: int) -> dict:
    """Where the words go, in output pixels: lines of runs, the block and the element's rect."""
    style = spec["style"]
    size = float(spec["font_size"])
    align = spec.get("align") or "center"
    kind = spec.get("kind") or "caption"
    text = _words(spec)
    margin = MARGIN_X * width
    max_width = max(size, style["wrap"] * width)
    lines, raw = _lines(text, style, size, max_width, align)
    spans = _emphasis_spans(text, style.get("emphasis") or [])
    tracking = style["tracking"]
    ascent, descent = float(raw["ascent"]), float(raw["descent"])
    leading = float(raw["leading"])

    # Each line's place in the text, so its runs can be cut where an emphasized phrase starts or ends.
    out_lines = []
    cursor = 0
    for n, line in enumerate(lines):
        lt = line["text"]
        start = text.find(lt, cursor) if lt else cursor
        if start < 0:
            start = cursor
        end = start + len(lt)
        cursor = end
        cuts = sorted({start, end, *[p for s in spans for p in (s[0], s[1]) if start < p < end]})
        runs = []
        for a, b in zip(cuts, cuts[1:]):
            which = next((s[2] for s in spans if s[0] <= a and b <= s[1]), None)
            e = style["emphasis"][which] if which is not None else None
            family, weight, italic = _run_style(style, e)
            piece = text[a:b]
            runs.append({"text": piece, "font": family, "weight": weight, "italic": italic, "emphasis": which,
                         "width": _advance(piece, family, weight, italic, size, tracking) if spans else None})
        if not spans:
            if runs:
                runs[0]["width"] = float(line["width"])
            lw = float(line["width"])
        else:
            # Trailing spaces at the end of a line take no room.
            if runs:
                last = runs[-1]
                bare = last["text"].rstrip(" ")
                if bare != last["text"]:
                    last["width"] = _advance(bare, last["font"], last["weight"], last["italic"], size, tracking)
            lw = sum(r["width"] for r in runs)
        out_lines.append({"runs": runs, "width": lw, "baseline": n * leading + ascent, "top": n * leading})
    block_w = max([ln["width"] for ln in out_lines] or [0.0])
    block_h = (len(out_lines) - 1) * leading + ascent + descent if out_lines else 0.0

    position = spec.get("position")
    if position:
        cx, cy = float(position[0]) * width, float(position[1]) * height
        left, top = cx - block_w / 2, cy - block_h / 2
    elif kind == "title":
        left, top = (width - block_w) / 2, (height - block_h) / 2
    elif kind == "label":
        left, top = margin, LABEL_TOP * height
    else:
        top = height - CAPTION_BOTTOM * height - block_h
        left = margin if align == "left" else (width - margin - block_w if align == "right" else (width - block_w) / 2)
    for ln in out_lines:
        off = 0.0 if align == "left" else (block_w - ln["width"] if align == "right" else (block_w - ln["width"]) / 2)
        ln["x"] = left + off
        ln["baseline"] += top
        ln["top"] += top
    words = {"x": left, "y": top, "w": block_w, "h": block_h}
    reach = _reach(style, size)
    pad = _box_pad(style, size)
    x0 = math.floor(max(0.0, left - pad[0] - reach))
    y0 = math.floor(max(0.0, top - pad[1] - reach))
    x1 = math.ceil(min(float(width), left + block_w + pad[0] + reach))
    y1 = math.ceil(min(float(height), top + block_h + pad[1] + reach))
    rect = {"x": x0, "y": y0, "w": max(1, x1 - x0), "h": max(1, y1 - y0)}
    return {"lines": out_lines, "words": words, "rect": rect, "size": size, "ascent": ascent,
            "descent": descent, "leading": leading}


def _box_pad(style: dict, size: float) -> tuple[float, float]:
    box = style.get("box")
    if not box:
        return 0.0, 0.0
    p = box["padding"] * size
    return p, p * 0.45


def _reach(style: dict, size: float) -> float:
    """How far past the words and their box an element's pixels can reach."""
    r = size * 0.15  # letters reaching past their line (accents, swashes)
    if style.get("stroke"):
        r += style["stroke"]["width"] * size
    extra = 0.0
    if style.get("shadow"):
        s = style["shadow"]
        extra = max(extra, (s["blur"] * 3 + max(abs(s["x"]), abs(s["y"]))) * size)
    if style.get("glow"):
        extra = max(extra, style["glow"]["size"] * size * 2.5)
    if style.get("long_shadow"):
        extra = max(extra, style["long_shadow"]["length"] * size)
    return r + extra + 2


# ---- drawing -------------------------------------------------------------------------------------

def _rgba(hex_color: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    r, g, b = looks.rgb(hex_color)
    return r, g, b, int(round(max(0.0, min(1.0, alpha)) * 255))


def _paint(c, p, box: tuple[float, float, float, float], alpha: float = 1.0):
    """A doodla fill for a paint across `box` (x, y, w, h)."""
    if not isinstance(p, dict):
        return _rgba(p, alpha)
    x, y, w, h = box
    d = p.get("direction", "horizontal")
    x0, y0, x1, y1 = (x, y, x + w, y) if d == "horizontal" else (x, y, x, y + h) if d == "vertical" else (x, y, x + w, y + h)
    colors = [_rgba(col, alpha) for col in p["colors"]]
    return c.linear_gradient(x0, y0, x1, y1, colors)


def _units(lay: dict, by: str) -> list[tuple]:
    """The pieces words come out in, in reading order: (line, run, offset in the run, text)."""
    out = []
    for li, ln in enumerate(lay["lines"]):
        for ri, run in enumerate(ln["runs"]):
            text = run["text"]
            if by == "words":
                i = 0
                for part in text.split(" "):
                    if part:
                        out.append((li, ri, i, part))
                    i += len(part) + 1
            else:
                for i, ch in enumerate(text):
                    if not ch.isspace():
                        out.append((li, ri, i, ch))
    return out


def unit_count(spec: dict, lay: dict, by: str) -> int:
    return len(_units(lay, by))


def _progress(anim: dict | None, n: int, i: int) -> float:
    if not anim:
        return 1.0
    units = anim.get("units")
    if units is not None:
        return float(units[i]) if i < len(units) else 1.0
    from productions.motion import unit_progress

    return unit_progress(float(anim.get("reveal", 1.0)), n, i, anim.get("by") or "letters")


def _draw_letters(g, lay: dict, style: dict, *, fill=True, stroke=True, emphasis=True, anim=None, alpha=1.0):
    size = lay["size"]
    words = lay["words"]
    block = (words["x"], words["y"], words["w"], words["h"])
    st = style.get("stroke") if stroke else None
    tracking = style["tracking"]
    by = (anim or {}).get("by")
    unit_mode = by in ("letters", "words", "typewriter") and (
        (anim or {}).get("units") is not None or float((anim or {}).get("reveal", 1.0)) < 1.0)
    pieces = []  # (text, x, baseline, run, line, alpha, rise)
    if unit_mode:
        units = _units(lay, "words" if by == "words" else "letters")
        n = len(units)
        for i, (li, ri, off, text) in enumerate(units):
            ln = lay["lines"][li]
            run = ln["runs"][ri]
            x = ln["x"] + sum(r["width"] for r in ln["runs"][:ri])
            if off:
                x += _advance(run["text"][:off], run["font"], run["weight"], run["italic"], size, tracking)
            u = _progress(anim, n, i)
            if u <= 0:
                continue
            rise = 0.0 if by == "typewriter" else (1 - u) * 0.28 * size
            pieces.append((text, x, ln["baseline"] + rise, run, ln, u if by != "typewriter" else 1.0))
    else:
        for ln in lay["lines"]:
            x = ln["x"]
            for run in ln["runs"]:
                piece = run["text"]
                if piece.strip():
                    pieces.append((piece.rstrip(" ") if run is ln["runs"][-1] else piece, x, ln["baseline"], run, ln, 1.0))
                x += run["width"]
    for text, x, baseline, run, ln, u in pieces:
        e = style["emphasis"][run["emphasis"]] if run["emphasis"] is not None else None
        font = _font(run["font"], run["weight"], run["italic"])
        paint = (e.get("fill") if e and emphasis else None) or style["fill"]
        g.push()
        if u * alpha < 1.0:
            g.opacity(max(0.0, u * alpha))
        g.text_font(font, size)
        if fill:
            g.fill(_paint(g, paint, block if not (e and e.get("fill")) else (x, ln["top"], run["width"], lay["leading"])))
        else:
            g.no_fill()
        if st and st["width"] > 0:
            g.stroke(_paint(g, st["paint"], block))
            g.stroke_weight(st["width"] * size * (2 if st["behind"] else 1))
            g.stroke_join("round")
        else:
            g.no_stroke()
        g.text(text, x, baseline, tracking=tracking, stroke_behind=bool(st and st["behind"]))
        g.pop()


def _draw_outlines(g, lay: dict, style: dict, progress: float):
    """The letters' outlines drawing themselves on, `progress` of their whole length."""
    dd = _dd()
    size = lay["size"]
    st = style.get("stroke")
    # In the letters' own color: an outline's color is often chosen to stand apart from them, not to read alone.
    color = looks.first_color(style["fill"])
    contours = []
    for ln in lay["lines"]:
        x = ln["x"]
        for run in ln["runs"]:
            if run["text"].strip():
                r = dd.text_paths(run["text"].rstrip(" "), x, ln["baseline"], font=_font(run["font"], run["weight"], run["italic"]),
                                  font_size=size, tracking=style["tracking"])
                for gl in r["glyphs"]:
                    contours += [c for c in gl["contours"] if len(c) > 1]
            x += run["width"]
    lengths = [float(((c[1:] - c[:-1]) ** 2).sum(axis=1).__pow__(0.5).sum()) for c in contours]
    left = sum(lengths) * max(0.0, min(1.0, progress))
    g.push()
    g.no_fill()
    g.stroke(color)
    g.stroke_weight(max(1.0, size * 0.035))
    g.stroke_join("round")
    for c, length in zip(contours, lengths):
        if left <= 0:
            break
        g.begin_shape()
        walked = 0.0
        g.vertex(float(c[0][0]), float(c[0][1]))
        for a, b in zip(c[:-1], c[1:]):
            step = float(((b - a) ** 2).sum() ** 0.5)
            if walked + step > left:
                f = (left - walked) / step if step else 0
                g.vertex(float(a[0] + (b[0] - a[0]) * f), float(a[1] + (b[1] - a[1]) * f))
                walked = left
                break
            g.vertex(float(b[0]), float(b[1]))
            walked += step
        g.end_shape()
        left -= length
    g.pop()


def _draw_highlights(g, lay: dict, style: dict):
    size = lay["size"]
    for ln in lay["lines"]:
        x = ln["x"]
        for run in ln["runs"]:
            e = style["emphasis"][run["emphasis"]] if run["emphasis"] is not None else None
            if e and e.get("highlight"):
                w = _advance(run["text"].rstrip(" "), run["font"], run["weight"], run["italic"], size, style["tracking"])
                top = ln["baseline"] - lay["ascent"] * 0.82
                h = (lay["ascent"] * 0.82 + lay["descent"] * 0.7)
                g.push()
                g.no_stroke()
                g.fill(_paint(g, e["highlight"], (x, top, w, h)))
                g.rect(x - size * 0.08, top, w + size * 0.16, h, size * 0.12)
                g.pop()
            x += run["width"]


def _draw_boxes(g, lay: dict, style: dict):
    box = style["box"]
    size = lay["size"]
    px, py = _box_pad(style, size)
    words = lay["words"]
    rects = []
    if box["lines"]:
        for ln in lay["lines"]:
            if ln["width"] <= 0:
                continue
            top = ln["baseline"] - lay["ascent"]
            bottom = ln["baseline"] + lay["descent"]
            rects.append((ln["x"] - px, top - py, ln["width"] + 2 * px, bottom - top + 2 * py))
        # Boxes of neighboring lines touch.
        for i in range(1, len(rects)):
            a, b = rects[i - 1], rects[i]
            mid = (a[1] + a[3] + b[1]) / 2
            rects[i - 1] = (a[0], a[1], a[2], mid - a[1])
            rects[i] = (b[0], mid, b[2], b[1] + b[3] - mid)
    else:
        rects.append((words["x"] - px, words["y"] - py, words["w"] + 2 * px, words["h"] + 2 * py))
    g.push()
    g.no_stroke()
    for (x, y, w, h) in rects:
        r = box["radius"] * min(h, w) / 2
        g.fill(_paint(g, box["paint"], (x, y, w, h), box["opacity"]))
        g.rect(x, y, w, h, r)
    g.pop()


def draw(spec: dict, lay: dict, scale: float, path: Path) -> None:
    """Draw the element into its rect at `scale` times the frame's size and write it to `path` (PNG)."""
    dd = _dd()
    style = looks.resolved(spec["style"])
    rect = lay["rect"]
    size = lay["size"]
    density = float(scale)
    c = dd.Canvas(rect["w"], rect["h"], density=density)

    def surface():
        g = c.create_graphics(rect["w"], rect["h"])
        g.translate(-rect["x"], -rect["y"])
        return g

    anim = spec.get("anim") or {}
    drawing = float(anim.get("draw", 1.0))
    body = surface()
    if style.get("box"):
        _draw_boxes(body, lay, style)
    _draw_highlights(body, lay, style)
    if style.get("knockout") and style.get("box"):
        body.erase()
        _draw_letters(body, lay, style, stroke=False, emphasis=False, anim=anim)
        body.no_erase()
    elif drawing < 1.0:
        # Outlines first; the letters fill in over the last part.
        fill_in = max(0.0, (drawing - 0.6) / 0.4)
        if fill_in > 0:
            _draw_letters(body, lay, style, anim=anim, alpha=fill_in)
        _draw_outlines(body, lay, style, drawing / 0.85)
    else:
        _draw_letters(body, lay, style, anim=anim)
    if anim.get("by") == "wipe" and float(anim.get("reveal", 1.0)) < 1.0:
        words = lay["words"]
        px = _box_pad(style, size)[0] + size * 0.1
        cut = words["x"] - px + float(anim["reveal"]) * (words["w"] + 2 * px)
        body.erase()
        body.no_stroke()
        body.rect(cut, rect["y"] - 10, rect["w"] + rect["x"] - cut + 20, rect["h"] + 20)
        body.no_erase()

    if style.get("long_shadow"):
        ls = style["long_shadow"]
        body.long_shadow(shadow_angle=math.radians(ls["angle"]), length=ls["length"] * size,
                         color=_hex_alpha(ls["color"], 1.0), fade=ls["fade"])
    if style.get("shadow"):
        s = style["shadow"]
        body.drop_shadow(shadow_offset=(s["x"] * size, s["y"] * size), blur=s["blur"] * size, color=s["color"],
                         opacity=s["opacity"])
    if style.get("glow"):
        gl = style["glow"]
        light = surface()
        _draw_letters(light, lay, style, stroke=False, anim=anim)
        light.neon(color=gl["color"], width=max(1.0, size * 0.035), glow=gl["size"] * size, strength=gl["strength"],
                   tube=False, fill=0.0, effect_only=True)
        _place(c, light)
    _place(c, body)
    blur = float(anim.get("blur", 0.0))
    if blur > 0:
        c.blur(radius=blur * size, edges="transparent")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.{threading.get_ident()}.png")
    c.save(str(tmp))
    os.replace(tmp, path)


def _place(c, layer) -> None:
    # An effect that reaches past a layer's edge grows it: it goes back where its origin now is.
    e = layer.extent
    c.image(layer, e[0], e[1])


def _hex_alpha(hex_color: str, alpha: float) -> str:
    return f"{hex_color}{int(round(alpha * 255)):02X}"
