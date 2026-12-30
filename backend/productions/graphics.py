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
import re
import threading
from functools import lru_cache
from pathlib import Path

from productions import elements, looks

# Part of every frame's key: a change here that moves a pixel must bump it.
ENGINE_VERSION = 2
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


def _lines(text: str, style: dict, size: float, max_width: float, align: str, features: str = "") -> list[dict]:
    """doodla's line breaks for the block, as alike in length as they can be."""
    dd = _dd()
    font = _font(style["font"], style["weight"], style["italic"])
    leading = f"{style['line_height'] * 100:.2f}%"

    def at(width):
        return dd.text_layout(text, 0, 0, width=width, align=align, valign="top", leading=leading, font=font,
                              font_size=size, tracking=style["tracking"], glyphs=False, features=features)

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
    """(start, end, which) for every place each emphasized phrase appears, earliest first, no overlaps.
    One with ``nth`` is that word of the text alone."""
    low = text.lower()
    spans = []
    for n, e in enumerate(emphasis):
        if "nth" in e:
            spans += [(*m.span(), n) for m in list(re.finditer(r"\S+", text))[e["nth"]:e["nth"] + 1]]
            continue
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
    features = spec.get("features") or ""
    lines, raw = _lines(text, style, size, max_width, align, features)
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
            "descent": descent, "leading": leading, "features": features}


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
        g.text(text, x, baseline, tracking=tracking, stroke_behind=bool(st and st["behind"]), features=lay.get("features") or "")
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


def moved_frame(src: Path, rect: dict, out_rect: dict, tr: dict, o: tuple[float, float], path: Path,
                loaded: dict | None = None) -> None:
    """A drawn frame moved as the player's CSS moves it (translate, then rotate and scale about `o`), drawn into
    `out_rect` (output pixels) with the browser's resampling, and written to `path`."""
    dd = _dd()
    key = str(src)
    img = loaded.get(key) if loaded is not None else None
    if img is None:
        img = dd.load_image(key)
        if loaded is not None:
            loaded[key] = img
    c = dd.Canvas(out_rect["w"], out_rect["h"])
    c.translate(o[0] + tr["dx"] - out_rect["x"], o[1] + tr["dy"] - out_rect["y"])
    c.rotate(math.radians(tr["rotation"]))
    c.scale(max(1e-6, tr["scale"]))
    if tr["opacity"] < 1.0:
        c.opacity(max(0.0, tr["opacity"]))
    # linear=False: resampled as a browser resamples, so the file moves the frame as the player does.
    c.image(img, rect["x"] - o[0], rect["y"] - o[1], rect["w"], rect["h"], linear=False)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.{threading.get_ident()}.png")
    c.save(str(tmp))
    os.replace(tmp, path)


def _hex_alpha(hex_color: str, alpha: float) -> str:
    return f"{hex_color}{int(round(alpha * 255)):02X}"


# ---- graphic elements ----------------------------------------------------------------------------
#
# An element spec is {"element": {...settings, "type"}, "style": a text style or None, "font_size",
# "anim": {draw, progress, word, blur}}. Places in the element are fractions of the frame; the
# adapter works in output pixels.

def _hash01(seed: str, i: int) -> float:
    import hashlib

    h = hashlib.blake2b(f"{seed}:{i}".encode(), digest_size=4).digest()
    return int.from_bytes(h, "little") / 2 ** 32


def _wobble(points, amount: float, seed: str):
    """Points nudged off their line a little, the same way every time: a hand-drawn line."""
    import numpy as np

    pts = np.asarray(points, float)
    if len(pts) < 3 or amount <= 0:
        return pts
    d = np.gradient(pts, axis=0)
    n = np.stack([-d[:, 1], d[:, 0]], axis=1)
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-9)
    k = len(pts)
    phase = [_hash01(seed, j) * 6.283 for j in range(3)]
    s = np.linspace(0, 1, k)
    off = amount * (0.6 * np.sin(s * 6.283 * 1.3 + phase[0]) + 0.3 * np.sin(s * 6.283 * 3.1 + phase[1])
                    + 0.1 * np.sin(s * 6.283 * 7.0 + phase[2]))
    return pts + n * off[:, None]


def _arrow_points(el: dict, W: int, H: int, n: int = 64):
    import numpy as np

    (x0, y0), (x1, y1) = el["start"], el["end"]
    a = np.array([x0 * W, y0 * H])
    b = np.array([x1 * W, y1 * H])
    mid = (a + b) / 2
    d = b - a
    normal = np.array([-d[1], d[0]])
    ctrl = mid + normal * float(el["bend"]) * 0.5
    t = np.linspace(0, 1, n)[:, None]
    return (1 - t) ** 2 * a + 2 * (1 - t) * t * ctrl + t ** 2 * b


def _ellipse_points(cx, cy, rx, ry, n=96, start=-1.9, turns=1.06):
    import numpy as np

    a = start + np.linspace(0, 6.283185 * turns, n)
    return np.stack([cx + rx * np.cos(a), cy + ry * np.sin(a)], axis=1)


def _short(W: int, H: int) -> float:
    return float(min(W, H))


def element_layout(spec: dict, W: int, H: int) -> dict:
    """The rect an element draws in (output pixels) and its main box, for the editor's outline."""
    el = spec["element"]
    t = el["type"]
    S = _short(W, H)
    reach = 2.0
    if el.get("glow"):
        reach += el["glow"]["size"] * S * 2.5
    if el.get("shadow"):
        sh = el["shadow"]
        reach += sh["blur"] * S * 3 + max(abs(sh["x"]), abs(sh["y"])) * S
    texts = None
    if t == "program":
        x, y, w, h = el["box"]
        main = {"x": x * W, "y": y * H, "w": w * W, "h": h * H}
        x0, y0 = math.floor(max(0.0, main["x"] - reach)), math.floor(max(0.0, main["y"] - reach))
        x1 = math.ceil(min(float(W), main["x"] + main["w"] + reach))
        y1 = math.ceil(min(float(H), main["y"] + main["h"] + reach))
        return {"rect": {"x": x0, "y": y0, "w": max(1, x1 - x0), "h": max(1, y1 - y0)}, "words": main, "texts": None}
    if t == "arrow":
        pts = _arrow_points(el, W, H)
        w = el["width"] * S
        x0, y0 = pts.min(axis=0)
        x1, y1 = pts.max(axis=0)
        reach += w * 4 + (S * 0.01 if el["hand"] else 0)
        main = {"x": float(x0), "y": float(y0), "w": float(x1 - x0), "h": float(y1 - y0)}
    elif t == "callout" and el["kind"] == "spotlight":
        x, y, w, h = el["box"]
        main = {"x": x * W, "y": y * H, "w": w * W, "h": h * H}
        return {"rect": {"x": 0, "y": 0, "w": int(W), "h": int(H)}, "words": main, "texts": None}
    elif t in ("lower_third", "counter", "captions"):
        texts, main = _worded_layout(spec, W, H)
        reach += _reach(spec["style"], float(spec["font_size"]))
    else:
        x, y, w, h = el["box"]
        main = {"x": x * W, "y": y * H, "w": w * W, "h": h * H}
        if t == "callout":
            pad = {"circle": 0.18, "highlight": 0.06, "underline": 0.0, "bracket": 0.08}[el["kind"]]
            reach += max(main["w"], main["h"]) * pad + el["width"] * S * 3
            if el["kind"] == "underline":
                reach += main["h"] * 0.4
        elif t == "shape" and el.get("stroke"):
            reach += el["stroke"]["width"] * S
    x0 = math.floor(max(0.0, main["x"] - reach))
    y0 = math.floor(max(0.0, main["y"] - reach))
    x1 = math.ceil(min(float(W), main["x"] + main["w"] + reach))
    y1 = math.ceil(min(float(H), main["y"] + main["h"] + reach))
    rect = {"x": x0, "y": y0, "w": max(1, x1 - x0), "h": max(1, y1 - y0)}
    return {"rect": rect, "words": main, "texts": texts}


def counter_text(el: dict, progress: float) -> str:
    v = el["start"] + (el["end"] - el["start"]) * max(0.0, min(1.0, progress))
    d = int(el["decimals"])
    body = f"{v:,.{d}f}" if el["separator"] else f"{v:.{d}f}"
    return f"{el['prefix']}{body}{el['suffix']}"


# Quiet this long between two words ends a group of captions; it stays on the screen for a part of it.
CAPTION_PAUSE = 1.0
CAPTION_STAYS = 0.4


def caption_word(el: dict, t: float) -> int | None:
    """The word being said `t` seconds in: the last one whose time has come. -1 while nothing is shown, None
    while the first ones are there before they are said."""
    word = max(0, sum(1 for w in el["times"] if w <= t + 1e-6) - 1)
    ends, times = el.get("ends") or [], el["times"]
    if word < len(ends):
        if t < times[0] - 1e-6:
            return None
        quiet = times[word + 1] - ends[word] if word + 1 < len(times) else 0.0
        if quiet > CAPTION_PAUSE and t > ends[word] + CAPTION_STAYS:
            return -1
    return word


def caption_page(el: dict, word: int) -> tuple[int, int]:
    """The words on screen while word `word` is said: (first, end) of its group."""
    g = max(1, int(el["group"]))
    n = len(el["words"])
    if word < 0:
        return 0, 0
    ends = el.get("ends") or []
    if ends:
        first = 0
        for i in range(1, n):
            if i - first >= g or el["times"][i] - ends[i - 1] > CAPTION_PAUSE:
                if i > word:
                    return first, i
                first = i
        return first, n
    first = (max(0, min(word, n - 1)) // g) * g
    return first, min(n, first + g)


def _worded_layout(spec: dict, W: int, H: int):
    """Text layouts of an element's words, in the element's text style."""
    el = spec["element"]
    style = spec["style"]
    size = float(spec["font_size"])
    anim = spec.get("anim") or {}
    t = el["type"]
    out = []
    if t == "lower_third":
        x, y, w, h = el["box"]
        left = x * W
        name = {"text": el["name"], "style": style, "font_size": size, "align": "left", "kind": "label",
                "position": None}
        role_style = dict(style, weight=looks.font_weight(style["font"], 500), caps=True, tracking=max(80, style["tracking"]),
                          fill=el["accent"], box=None, shadow=None, glow=None, long_shadow=None, emphasis=[])
        role = {"text": el["role"], "style": role_style, "font_size": size * 0.5, "align": "left", "kind": "label",
                "position": None}
        nl = layout(name, W, H)
        rl = layout(role, W, H) if el["role"] else None
        bar = size * 0.14
        gap = size * 0.22
        block_h = nl["words"]["h"] + ((rl["words"]["h"] + gap) if rl else 0)
        top = (y + h) * H - block_h
        tx = left + bar + size * 0.45
        if el["side"] == "right":
            tx = (x + w) * W - bar - size * 0.45 - max(nl["words"]["w"], rl["words"]["w"] if rl else 0)
        nl = _moved(nl, tx - nl["words"]["x"], top - nl["words"]["y"])
        out.append(("name", name, nl))
        if rl:
            rl = _moved(rl, tx - rl["words"]["x"], top + nl["words"]["h"] + gap - rl["words"]["y"])
            out.append(("role", role, rl))
        wmax = max(lay["words"]["w"] for _, _, lay in out)
        pad = size * 0.35
        bx = (tx - bar - size * 0.45) if el["side"] == "left" else tx - pad
        main = {"x": bx, "y": top - pad, "w": wmax + bar + size * 0.45 + pad * (1 if el["side"] == "left" else 2) + pad,
                "h": block_h + 2 * pad}
        return out, main
    if t == "counter":
        text = anim["counted"] if "counted" in anim else counter_text(el, float(anim.get("progress", 1.0)))
        final = counter_text(el, 1.0)
        # Figures all one width, so the number does not shake as it counts.
        spec_t = {"text": text, "style": style, "font_size": size, "align": "center", "kind": "title",
                  "position": el["at"], "features": "tnum"}
        lay = layout(spec_t, W, H)
        widest = layout(dict(spec_t, text=final), W, H)
        main = dict(widest["words"])
        main["x"] = min(main["x"], lay["words"]["x"])
        main["w"] = max(main["w"], lay["words"]["w"])
        out.append(("number", spec_t, lay))
        return out, main
    # captions: the group of words being said, the current one picked out.
    word = int(anim.get("word", 0))
    first, end = caption_page(el, word)
    words = el["words"][first:end]
    text = " ".join(words)
    current = word - first
    st = dict(style)
    if el["mode"] != "plain" and 0 <= current < len(words) and anim.get("word") is not None:
        # The word being said, in the style the captions pick it out with.
        emph = {"words": words[current]}
        if el.get("ends"):
            emph["nth"] = len(" ".join(words[:current]).split())
        if el["mode"] == "highlight":
            emph["highlight"] = el["accent"]
        elif el["mode"] == "color":
            emph["fill"] = el["accent"]
        else:
            emph["fill"] = el["accent"]
            emph["weight"] = looks.font_weight(style["font"], 900)
        st["emphasis"] = [emph]
    spec_t = {"text": text, "style": st, "font_size": size, "align": "center", "kind": "caption",
              "position": el["at"]}
    lay = layout(spec_t, W, H)
    # The longest group, so the rect holds every page.
    widest = lay["rect"]
    out.append(("words", spec_t, lay))
    return out, dict(lay["words"], **{"_widest": widest})


def _moved(lay: dict, dx: float, dy: float) -> dict:
    out = dict(lay)
    out["lines"] = [dict(ln, x=ln["x"] + dx, baseline=ln["baseline"] + dy, top=ln["top"] + dy) for ln in lay["lines"]]
    out["words"] = dict(lay["words"], x=lay["words"]["x"] + dx, y=lay["words"]["y"] + dy)
    r = lay["rect"]
    out["rect"] = dict(r, x=r["x"] + dx, y=r["y"] + dy)
    return out


def _line_end(g, kind: str, tip, direction, w: float, color):
    """An arrow's end: its head, a dot, a square or a bar, at `tip` pointing along `direction`."""
    if kind == "none":
        return
    import numpy as np

    d = np.asarray(direction, float)
    d /= max(1e-9, float(np.linalg.norm(d)))
    n = np.array([-d[1], d[0]])
    tip = np.asarray(tip, float)
    size = w * 3.6
    g.push()
    solid = kind.endswith("-solid")
    if kind.startswith("arrow"):
        back = tip - d * size
        a, b = back + n * size * 0.62, back - n * size * 0.62
        if solid:
            g.no_stroke()
            g.fill(color)
            g.triangle(float(tip[0]), float(tip[1]), float(a[0]), float(a[1]), float(b[0]), float(b[1]))
        else:
            g.no_fill()
            g.stroke(color)
            g.stroke_weight(w)
            g.stroke_join("round")
            g.begin_shape()
            g.vertex(float(a[0]), float(a[1]))
            g.vertex(float(tip[0]), float(tip[1]))
            g.vertex(float(b[0]), float(b[1]))
            g.end_shape()
    elif kind.startswith("circle"):
        r = size * 0.42
        if solid:
            g.no_stroke()
            g.fill(color)
        else:
            g.no_fill()
            g.stroke(color)
            g.stroke_weight(w)
        g.circle(float(tip[0]), float(tip[1]), r * 2)
    elif kind.startswith("square"):
        r = size * 0.4
        pts = [tip + (d * sx + n * sy) * r for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        if solid:
            g.no_stroke()
            g.fill(color)
        else:
            g.no_fill()
            g.stroke(color)
            g.stroke_weight(w)
        g.begin_shape()
        for p in pts:
            g.vertex(float(p[0]), float(p[1]))
        g.end_shape(g.CLOSE)
    elif kind == "bar":
        a, b = tip + n * size * 0.55, tip - n * size * 0.55
        g.stroke(color)
        g.stroke_weight(w)
        g.line(float(a[0]), float(a[1]), float(b[0]), float(b[1]))
    g.pop()


def _poly(g, pts, close=False):
    g.begin_shape()
    for p in pts:
        g.vertex(float(p[0]), float(p[1]))
    g.end_shape(g.CLOSE if close else None)


def _partial(pts, p: float):
    """The first `p` of a polyline's length."""
    import numpy as np

    pts = np.asarray(pts, float)
    if p >= 1 or len(pts) < 2:
        return pts
    seg = np.linalg.norm(pts[1:] - pts[:-1], axis=1)
    total = float(seg.sum())
    want = total * max(0.0, p)
    acc = np.concatenate([[0.0], np.cumsum(seg)])
    k = int(np.searchsorted(acc, want))
    if k <= 0:
        return pts[:1]
    f = (want - acc[k - 1]) / max(1e-9, seg[k - 1])
    end = pts[k - 1] + (pts[k] - pts[k - 1]) * f
    return np.vstack([pts[:k], end])


_SVG_NAMED = {"black": "#000000", "white": "#FFFFFF", "red": "#FF0000", "green": "#008000", "blue": "#0000FF",
              "yellow": "#FFFF00", "orange": "#FFA500", "gray": "#808080", "grey": "#808080", "purple": "#800080"}


def _svg_matrix(text: str | None):
    """An SVG transform attribute as [a, b, c, d, e, f] (x' = a x + c y + e, y' = b x + d y + f)."""
    import re

    m = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    for name, args in re.findall(r"(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)", text or ""):
        v = [float(x) for x in re.split(r"[\s,]+", args.strip()) if x]
        if name == "matrix" and len(v) == 6:
            t = v
        elif name == "translate":
            t = [1, 0, 0, 1, v[0], v[1] if len(v) > 1 else 0.0]
        elif name == "scale":
            t = [v[0], 0, 0, v[1] if len(v) > 1 else v[0], 0, 0]
        elif name == "rotate":
            a = math.radians(v[0])
            cx, cy = (v[1], v[2]) if len(v) == 3 else (0.0, 0.0)
            ca, sa = math.cos(a), math.sin(a)
            t = [ca, sa, -sa, ca, cx - ca * cx + sa * cy, cy - sa * cx - ca * cy]
        elif name == "skewX":
            t = [1, 0, math.tan(math.radians(v[0])), 1, 0, 0]
        elif name == "skewY":
            t = [1, math.tan(math.radians(v[0])), 0, 1, 0, 0]
        else:
            continue
        m = _svg_mul(m, t)
    return m


def _svg_mul(m, t):
    """m then t applied after it, as SVG nests them: the parent's m, the child's t."""
    a, b, c, d, e, f = m
    A, B, C, D, E, F = t
    return [a * A + c * B, b * A + d * B, a * C + c * D, b * C + d * D, a * E + c * F + e, b * E + d * F + f]


def _svg_color(v):
    if not v or v in ("none", "currentColor", "inherit"):
        return v
    v = _SVG_NAMED.get(v.strip().lower(), v.strip())
    try:
        return looks.color(v, "svg color")
    except looks.StyleError:
        return None


def _svg_paths(svg: str):
    """(viewBox, [(path data, fill, stroke, stroke width, matrix)]) from the text of an SVG file.

    Groups pass their transforms, fills and strokes down (as attributes or in style=); shapes become paths.
    """
    import xml.etree.ElementTree as ET

    root = ET.fromstring(svg)
    vb = root.get("viewBox")
    if vb:
        box = [float(v) for v in vb.replace(",", " ").split()]
    else:
        box = [0.0, 0.0, float(str(root.get("width", "24")).rstrip("px")), float(str(root.get("height", "24")).rstrip("px"))]
    out = []

    def attrs(node, inherited):
        got = dict(inherited)
        style = {k.strip(): v.strip() for k, _, v in (p.partition(":") for p in (node.get("style") or "").split(";")) if v}
        for key in ("fill", "stroke", "stroke-width"):
            v = style.get(key, node.get(key))
            if v is not None:
                got[key] = v
        return got

    def walk(node, matrix, inherited):
        tag = node.tag.split("}")[-1]
        if tag in ("defs", "clipPath", "mask", "title", "desc", "style", "metadata"):
            return
        here = attrs(node, inherited)
        m = _svg_mul(matrix, _svg_matrix(node.get("transform"))) if node.get("transform") else matrix
        d = None
        if tag == "path":
            d = node.get("d")
        elif tag == "rect":
            x, y = float(node.get("x", 0)), float(node.get("y", 0))
            w, h = float(node.get("width", 0)), float(node.get("height", 0))
            d = f"M{x} {y} L{x + w} {y} L{x + w} {y + h} L{x} {y + h} Z"
        elif tag in ("circle", "ellipse"):
            cx, cy = float(node.get("cx", 0)), float(node.get("cy", 0))
            rx = float(node.get("r", node.get("rx", 0)))
            ry = float(node.get("r", node.get("ry", 0)))
            d = f"M{cx - rx} {cy} A{rx} {ry} 0 1 0 {cx + rx} {cy} A{rx} {ry} 0 1 0 {cx - rx} {cy} Z"
        elif tag in ("polygon", "polyline"):
            nums = [float(v) for v in node.get("points", "").replace(",", " ").split()]
            pts = list(zip(nums[::2], nums[1::2]))
            if pts:
                d = "M" + " L".join(f"{a} {b}" for a, b in pts) + (" Z" if tag == "polygon" else "")
        elif tag == "line":
            d = f"M{node.get('x1', 0)} {node.get('y1', 0)} L{node.get('x2', 0)} {node.get('y2', 0)}"
        if d:
            out.append((d, _svg_color(here.get("fill")), _svg_color(here.get("stroke")), here.get("stroke-width"), m))
        for child in node:
            walk(child, m, here)

    walk(root, [1.0, 0.0, 0.0, 1.0, 0.0, 0.0], {})
    return box, out


def _draw_icon(g, el: dict, W: int, H: int, progress_draw: float):
    dd = _dd()
    x, y, w, h = el["box"]
    bx, by, bw, bh = x * W, y * H, w * W, h * H
    color = looks.first_color(el["color"])
    if el.get("svg"):
        box, paths = _svg_paths(el["svg"])
        lines = False
    else:
        box, paths = [0.0, 0.0, 24.0, 24.0], [(elements.ICON_PATHS[el["name"]], None, None, None, None)]
        lines = el["name"] in elements.ICON_LINES
    s = min(bw / box[2], bh / box[3])
    ox = bx + (bw - box[2] * s) / 2 - box[0] * s
    oy = by + (bh - box[3] * s) / 2 - box[1] * s
    for d, fill, stroke, sw, m in paths:
        path = dd.Path(d)
        if m is not None:
            path = path.transform(*m)
        path = path.transform(s, 0, 0, s, ox, oy)
        scale_sw = s * (math.hypot(m[0], m[1]) if m is not None else 1.0)
        # A logo keeps its own colors; what it leaves uncolored takes the element's color (black is SVG's own default).
        own_fill = fill if (el.get("svg") and fill and fill.startswith("#")) else None
        own_stroke = stroke if (el.get("svg") and stroke and stroke.startswith("#")) else None
        filled = not lines and fill != "none"
        stroked = lines or bool(stroke and stroke != "none")
        if filled:
            g.push()
            g.no_stroke()
            g.fill(own_fill or color)
            if progress_draw < 1:
                g.opacity(progress_draw)
            g.draw_path(path)
            g.pop()
        if stroked:
            g.push()
            g.no_fill()
            g.stroke(own_stroke or color)
            g.stroke_weight(float(sw or (2.2 if lines else 1.0)) * scale_sw)
            g.stroke_join("round")
            if progress_draw < 1:
                L = path.length()
                g.stroke_dash(L * progress_draw + 1e-3, L + 1)
            g.draw_path(path)
            g.pop()


def draw_element(spec: dict, lay: dict, scale: float, path: Path, W: int, H: int) -> None:
    """Draw a graphic element into its rect at `scale` and write it to `path` (PNG)."""
    import numpy as np

    dd = _dd()
    el = spec["element"]
    t = el["type"]
    anim = spec.get("anim") or {}
    drawn = float(anim.get("draw", 1.0))
    progress = float(anim.get("progress", 1.0))
    rect = lay["rect"]
    S = _short(W, H)
    c = dd.Canvas(rect["w"], rect["h"], density=float(scale))
    body = c.create_graphics(rect["w"], rect["h"])
    body.translate(-rect["x"], -rect["y"])
    seed = spec.get("seed", "")
    glow_src = None

    if t == "shape":
        x, y, w, h = (el["box"][0] * W, el["box"][1] * H, el["box"][2] * W, el["box"][3] * H)
        cx, cy = x + w / 2, y + h / 2
        sh = el["shape"]
        if sh == "line":
            pts = np.array([[x, y], [x + w, y + h]])
        elif sh == "ellipse":
            pts = _ellipse_points(cx, cy, w / 2, h / 2, 128, 0.0, 1.0)
        elif sh in ("polygon", "star"):
            n = int(el["sides"])
            k = n * 2 if sh == "star" else n
            a = -math.pi / 2 + np.arange(k) * 2 * math.pi / k
            r = np.where(np.arange(k) % 2 == 1, 0.45, 1.0) if sh == "star" else np.ones(k)
            pts = np.stack([cx + r * np.cos(a) * w / 2, cy + r * np.sin(a) * h / 2], axis=1)
        else:
            pts = None
        if el["hand"] and pts is not None:
            pts = _wobble(np.vstack([pts, pts[:1]]) if sh != "line" else np.linspace(pts[0], pts[1], 32), S * 0.004, seed)
        body.push()
        fill_a = 1.0 if drawn >= 1 else max(0.0, (drawn - 0.6) / 0.4)
        if el["fill"] is not None and sh != "line" and fill_a > 0:
            body.fill(_paint(body, el["fill"], (x, y, w, h), fill_a))
        else:
            body.no_fill()
        st = el.get("stroke")
        if st or sh == "line":
            paint = st["paint"] if st else el["fill"] or "#FFFFFF"
            sw = (st["width"] if st else 0.006) * S
            body.stroke(_paint(body, paint, (x, y, w, h)))
            body.stroke_weight(sw)
            body.stroke_join("round")
        else:
            body.no_stroke()
        if pts is None:
            r = el["radius"] * min(w, h) / 2 if sh == "rounded" else 0
            body.rect(x, y, w, h, r) if r else body.rect(x, y, w, h)
        else:
            if drawn < 1:
                if sh != "line" and el["fill"] is not None and fill_a > 0:
                    body.push()
                    body.no_stroke()
                    _poly(body, pts, close=True)
                    body.pop()
                body.no_fill()
                _poly(body, _partial(pts, drawn), close=False)
            else:
                _poly(body, pts, close=sh != "line")
        body.pop()
    elif t == "arrow":
        pts = _arrow_points(el, W, H)
        w = el["width"] * S
        if el["hand"]:
            pts = _wobble(pts, S * 0.004, seed)
        color = _paint(body, el["color"], (float(pts[:, 0].min()), float(pts[:, 1].min()), 1, 1))
        solid_color = looks.first_color(el["color"])
        shown = _partial(pts, drawn)
        # The line stops short of a solid head, so the head's point is the end.
        head_len = w * 3.6 if el["head"].startswith("arrow") and drawn >= 0.999 else 0
        line_pts = _partial(shown, 1 - head_len / max(1e-6, float(np.linalg.norm(np.diff(shown, axis=0), axis=1).sum()))) if head_len else shown
        body.push()
        body.no_fill()
        body.stroke(color)
        body.stroke_weight(w)
        body.stroke_join("round")
        if len(line_pts) > 1:
            _poly(body, line_pts)
        body.pop()
        if len(shown) > 1:
            tip = shown[-1]
            direction = shown[-1] - shown[max(0, len(shown) - 4)]
            if drawn > 0.02:
                _line_end(body, el["head"], tip, direction, w, solid_color)
            _line_end(body, el["tail"], pts[0], pts[0] - pts[min(3, len(pts) - 1)], w, solid_color)
    elif t == "callout":
        x, y, w, h = (el["box"][0] * W, el["box"][1] * H, el["box"][2] * W, el["box"][3] * H)
        kind = el["kind"]
        sw = el["width"] * S
        color = looks.first_color(el["color"])
        if kind == "spotlight":
            body.push()
            body.no_stroke()
            body.fill(0, 0, 0, int(255 * el["dim"] * drawn))
            body.rect(rect["x"], rect["y"], rect["w"], rect["h"])
            body.erase()
            cx, cy = x + w / 2, y + h / 2
            steps = 16
            for i in range(steps):
                k = 1.0 + (steps - 1 - i) * 0.012
                body.erase(255 / (steps - i), 0)
                body.ellipse(cx, cy, w * k, h * k)
            body.no_erase()
            body.pop()
        elif kind == "highlight":
            body.push()
            body.no_stroke()
            body.fill(_paint(body, el["color"], (x, y, w, h), 0.45))
            ww = w * drawn
            body.rect(x - h * 0.06, y, ww + h * 0.12, h, h * 0.18)
            body.pop()
        else:
            if kind == "circle":
                pts = _ellipse_points(x + w / 2, y + h / 2, w * 0.62, h * 0.66, 110)
            elif kind == "underline":
                pts = np.linspace([x, y + h + sw * 1.5], [x + w, y + h + sw * 0.5], 40)
            else:  # bracket: two corners, top left and bottom right
                m = min(w, h) * 0.22
                pad = sw * 2
                a = [[x - pad + m, y - pad], [x - pad, y - pad], [x - pad, y - pad + m]]
                b = [[x + w + pad - m, y + h + pad], [x + w + pad, y + h + pad], [x + w + pad, y + h + pad - m]]
                pts = None
                body.push()
                body.no_fill()
                body.stroke(color)
                body.stroke_weight(sw)
                body.stroke_join("round")
                _poly(body, _partial(np.array(a, float), min(1.0, drawn * 2)))
                if drawn > 0.5:
                    _poly(body, _partial(np.array(b, float), (drawn - 0.5) * 2))
                body.pop()
            if pts is not None:
                if el["hand"]:
                    pts = _wobble(pts, S * 0.005, seed)
                body.push()
                body.no_fill()
                body.stroke(color)
                body.stroke_weight(sw)
                body.stroke_join("round")
                _poly(body, _partial(pts, drawn))
                body.pop()
    elif t == "icon":
        _draw_icon(body, el, W, H, drawn)
    elif t == "program":
        img = _program_frame(el, anim, rect, scale, W, H)
        body.image(img, rect["x"], rect["y"], rect["w"], rect["h"])
    elif t == "progress":
        x, y, w, h = (el["box"][0] * W, el["box"][1] * H, el["box"][2] * W, el["box"][3] * H)
        value = float(el["value"]) * progress
        r = el["radius"] * h / 2
        body.push()
        body.no_stroke()
        steps = int(el["steps"])
        if steps:
            gap = w / steps
            d = min(h, gap * 0.6)
            for i in range(steps):
                on = (i + 0.5) / steps <= value + 1e-6
                if on:
                    body.fill(_paint(body, el["color"], (x, y, w, h)))
                elif el["track"] is not None:
                    body.fill(_paint(body, el["track"], (x, y, w, h), el["track_opacity"]))
                else:
                    continue
                body.circle(x + gap * (i + 0.5), y + h / 2, d)
        else:
            if el["track"] is not None:
                body.fill(_paint(body, el["track"], (x, y, w, h), el["track_opacity"]))
                body.rect(x, y, w, h, r)
            if value > 0:
                body.fill(_paint(body, el["color"], (x, y, w, h)))
                body.rect(x, y, max(h * 0.0, w * value), h, min(r, w * value / 2))
        body.pop()
    else:  # worded: lower third, counter, captions
        texts = lay.get("texts") or []
        if t == "lower_third":
            main = lay["words"]
            size = float(spec["font_size"])
            bar = size * 0.14
            body.push()
            body.no_stroke()
            if el["panel"] is not None:
                body.fill(_paint(body, el["panel"], (main["x"], main["y"], main["w"], main["h"]), el["panel_opacity"]))
                body.rect(main["x"], main["y"], main["w"] * min(1.0, drawn * 1.4), main["h"], size * 0.08)
            body.fill(_paint(body, el["accent"], (main["x"], main["y"], bar, main["h"])))
            bx = main["x"] if el["side"] == "left" else main["x"] + main["w"] - bar
            body.rect(bx, main["y"], bar, main["h"] * min(1.0, drawn * 2))
            body.pop()
        words = c.create_graphics(rect["w"], rect["h"])
        words.translate(-rect["x"], -rect["y"])
        for name, sp, ly in texts:
            st = looks.resolved(sp["style"])
            if st.get("box"):
                _draw_boxes(words, ly, st)
            _draw_highlights(words, ly, st)
            alpha = 1.0 if t != "lower_third" else max(0.0, min(1.0, (drawn - 0.3) / 0.5))
            if alpha > 0:
                # Words come out letter by letter or word by word as text does; a wipe is done below.
                text_anim = anim if anim.get("by") in ("letters", "words", "typewriter") else None
                _draw_letters(words, ly, st, alpha=alpha, anim=text_anim)
        st0 = looks.resolved(texts[0][1]["style"]) if texts else None
        if st0 and st0.get("shadow"):
            s = st0["shadow"]
            size = float(spec["font_size"])
            words.drop_shadow(shadow_offset=(s["x"] * size, s["y"] * size), blur=s["blur"] * size, color=s["color"],
                              opacity=s["opacity"])
        if st0 and st0.get("glow"):
            gl = st0["glow"]
            size = float(spec["font_size"])
            light = c.create_graphics(rect["w"], rect["h"])
            light.translate(-rect["x"], -rect["y"])
            for name, sp, ly in texts:
                _draw_letters(light, ly, looks.resolved(sp["style"]), stroke=False)
            light.neon(color=gl["color"], width=max(1.0, size * 0.035), glow=gl["size"] * size, strength=gl["strength"],
                       tube=False, fill=0.0, effect_only=True)
            glow_src = light
        _place(c, body)
        body = words

    if t not in ("lower_third", "counter", "captions"):
        if el.get("shadow"):
            s = el["shadow"]
            body.drop_shadow(shadow_offset=(s["x"] * S, s["y"] * S), blur=s["blur"] * S, color=s["color"], opacity=s["opacity"])
        if el.get("glow"):
            gl = el["glow"]
            body.neon(color=gl["color"], width=max(1.0, S * 0.003), glow=gl["size"] * S, strength=gl["strength"],
                      tube=False, fill=1.0)
    if glow_src is not None:
        _place(c, glow_src)
    _place(c, body)
    worded = t in ("lower_third", "counter", "captions")
    reveal = float(anim.get("reveal", 1.0))
    if reveal < 1.0 and (anim.get("by") == "wipe" or not worded):
        # Wiped on from the left (graphics without words come out this way whatever the kind).
        main = lay["words"]
        pad = S * 0.02
        cut = main["x"] - pad + reveal * (main["w"] + 2 * pad) - rect["x"]
        c.erase()
        c.no_stroke()
        c.rect(cut, -10, rect["w"] - cut + 20, rect["h"] + 20)
        c.no_erase()
    blur = float(anim.get("blur", 0.0))
    if blur > 0:
        c.blur(radius=blur * S * 0.1, edges="transparent")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.{threading.get_ident()}.png")
    c.save(str(tmp))
    os.replace(tmp, path)


# Frames of drawings drawn ahead, many in one sandboxed process (``draw_program_frames``), by
# (drawing, t, width): the frames' own drawing picks them up instead of starting a process each.
_ahead = threading.local()
# What one sandboxed process returns at most: frames of packed RGBA, in bytes.
PROGRAM_BATCH_BYTES = 96 * 1024 * 1024


def _program_size(el: dict, scale: float, W: int, H: int) -> tuple[int, int]:
    """The drawing's box in pixels at `scale`: it is drawn this wide and fitted into it."""
    _, _, w, h = el["box"]
    return max(2, round(w * W * scale)), max(2, round(h * H * scale))


def _program_key(el: dict, t: float, bw: int) -> str:
    import json

    return json.dumps([el["source"], el.get("props") or {}, round(float(t), 6), bw], sort_keys=True)


# The shape each drawing came out in, height over width, once one of its frames was drawn: what sizes its
# batches (its box does not: the drawing is drawn in its own shape, then fitted).
_shapes: dict[str, float] = {}
# Why a batch is drawn again in halves, down to single frames: it was too big or too slow for one process.
_SPLIT = ("TooManyFrames", "TimeoutError", "MemoryError")


def _shape_key(el: dict) -> str:
    import json

    return json.dumps([el["source"], el.get("props") or {}], sort_keys=True)


def program_frames_each(el: dict, times: list[float], bw: int, done, first: int = 0) -> None:
    """Frames of an agent's doodla program at `times`, `bw` pixels wide, drawn in the sandbox Prints use: one
    process for all of them. ``done(i, image or exception)`` is called for each, as soon as its process is
    back. A batch one process cannot return or finish in time is drawn again in halves, down to single
    frames, under the same limits; only a frame that fails on its own fails."""
    from scalable_image_worker import ScalableImageWorkerError

    try:
        images = _program_frames(el, times, bw)
    except ScalableImageWorkerError as exc:
        if len(times) < 2 or exc.error_type not in _SPLIT:
            for i in range(len(times)):
                done(first + i, exc)
            return
        half = len(times) // 2
        program_frames_each(el, times[:half], bw, done, first)
        program_frames_each(el, times[half:], bw, done, first + half)
        return
    for i, im in enumerate(images):
        done(first + i, im)


def program_frames(el: dict, times: list[float], bw: int) -> list:
    """``program_frames_each`` as a list of PIL RGBA images in the order of `times`; raises if any failed."""
    out: list = [None] * len(times)

    def done(i, res):
        out[i] = res

    program_frames_each(el, times, bw, done)
    for res in out:
        if isinstance(res, Exception):
            raise res
    return out


def _program_frames(el: dict, times: list[float], bw: int) -> list:
    import asyncio
    import tempfile

    from PIL import Image

    from scalable_image_worker import DEFAULT_RENDER_TIMEOUT, run_scalable_worker

    with tempfile.TemporaryDirectory(prefix="video-drawing-") as tmp:
        out = Path(tmp) / "frames.rgba"
        resp = asyncio.run(run_scalable_worker({
            "mode": "render", "program_source": el["source"], "filename": "drawing.py", "props": el.get("props") or {},
            "times": [float(t) for t in times], "width": bw, "format": "png", "facts": False,
            "output_path": str(out), "output_root": tmp,
        }, timeout=DEFAULT_RENDER_TIMEOUT))
        if not resp.get("ok", True):
            raise RuntimeError(resp.get("error") or resp.get("message") or "the drawing failed")
        w, h = int(resp["width"]), int(resp["height"])
        _shapes[_shape_key(el)] = h / max(1, w)
        data = out.read_bytes()
    n = w * h * 4
    if len(data) != n * len(times):
        raise RuntimeError("the drawing returned fewer frames than asked for")
    return [Image.frombuffer("RGBA", (w, h), data[i * n:(i + 1) * n], "raw", "RGBA", 0, 1)
            for i in range(len(times))]


def program_batch_limit(el: dict, scale: float, W: int, H: int) -> int:
    """How many frames of this drawing one process may draw: as many as fit PROGRAM_BATCH_BYTES."""
    bw, bh = _program_size(el, scale, W, H)
    # Its height is the drawing's own shape at that width: known once a frame of it was drawn; till then a guess
    # from its box, and a batch that turns out too big is drawn again in halves (program_frames).
    shape = _shapes.get(_shape_key(el))
    h = math.ceil(bw * shape) if shape else max(bw, bh)
    return max(1, PROGRAM_BATCH_BYTES // (bw * h * 4 * 2))


def draw_program_frames(jobs: list[tuple[dict, dict, float, Path]], W: int, H: int, published=None) -> None:
    """Draw several frames of one drawing (same program, props, rect and scale; different t): the program
    runs once for all of them, then each frame is finished as ``draw_element`` finishes one, as soon as its
    process is back. ``published(i, error or None)`` says when frame i is written, or why it is not."""
    el, scale = jobs[0][0]["element"], jobs[0][2]
    bw, _ = _program_size(el, scale, W, H)
    times = [float((spec.get("anim") or {}).get("t", 0.0)) for spec, _, _, _ in jobs]
    report = published or (lambda i, err: None)

    def done(i, res):
        if isinstance(res, Exception):
            report(i, res)
            return
        spec, lay, sc, path = jobs[i]
        _ahead.frames = {_program_key(el, times[i], bw): res}
        try:
            draw_element(spec, lay, sc, path, W, H)
        except Exception as exc:
            report(i, exc)
            return
        finally:
            _ahead.frames = None
        report(i, None)

    program_frames_each(el, times, bw, done)


def _program_frame(el: dict, anim: dict, rect: dict, scale: float, W: int, H: int):
    """One frame of a doodla program of the program's own, as a PIL RGBA image the size of `rect` (at `scale`),
    fitted into the element's box. Drawn ahead by ``draw_program_frames``, or here in a process of its own."""
    from PIL import Image

    x, y, _, _ = el["box"]
    bw, bh = _program_size(el, scale, W, H)
    t = float(anim.get("t", 0.0))
    im = (getattr(_ahead, "frames", None) or {}).get(_program_key(el, t, bw))
    if im is None:
        im = program_frames(el, [t], bw)[0]
    # Fitted into its box, keeping its shape.
    k = min(bw / im.width, bh / im.height)
    fitted = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    canvas = Image.new("RGBA", (max(1, round(rect["w"] * scale)), max(1, round(rect["h"] * scale))), (0, 0, 0, 0))
    ox = round((x * W - rect["x"]) * scale + (bw - fitted.width) / 2)
    oy = round((y * H - rect["y"]) * scale + (bh - fitted.height) / 2)
    canvas.alpha_composite(fitted, (max(0, ox), max(0, oy)))
    return canvas
