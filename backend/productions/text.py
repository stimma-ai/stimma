"""Text pictures for productions.

Each text item becomes one transparent PNG the size of the frame, rendered here with PIL from
the fonts the app bundles. The player and the renderer both show that picture, so text looks
the same in both. Pictures are cached by a hash of everything that affects their pixels.

PIL is imported lazily: ``available_fonts`` is called on every program run and must stay cheap.
"""

from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path

FONTS_DIR = Path(__file__).resolve().parent.parent / "render_fonts"
DEFAULT_FONT = "LiberationSans-Bold"
# Fonts tried, in order, for characters the chosen font has no glyph for.
FALLBACK_FONTS = ("LiberationSans-Bold", "ZenMaruGothic-Regular", "Jua-Regular")
RENDER_VERSION = 1

LINE_HEIGHT = 1.2
MARGIN_X = 0.06      # of the frame width, on each side
CAPTION_BOTTOM = 0.08  # caption block's bottom edge above the frame bottom, of the frame height
LABEL_TOP = 0.06     # label block's top edge, of the frame height


def _font_files() -> dict[str, Path]:
    out: dict[str, Path] = {}
    for d in (FONTS_DIR, FONTS_DIR / "prints"):
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.suffix.lower() in (".ttf", ".otf") and p.stem not in out:
                out[p.stem] = p
    return out


def available_fonts() -> list[str]:
    """Names a program may pass as ``font=``: the bundled font files' names."""
    return sorted(_font_files())


def text_image_path(cache_dir: Path, key: str) -> Path:
    if not key or not all(c in "0123456789abcdef" for c in key):
        raise ValueError(f"not a text picture key: {key!r}")
    return Path(cache_dir) / f"{key}.png"


def text_key(item: dict, width: int, height: int) -> str:
    spec = {
        "v": RENDER_VERSION, "w": int(width), "h": int(height),
        "text": item.get("text") or "", "style": item.get("style") or "caption",
        "size": _font_size(item, height), "color": item.get("color") or "#FFFFFF",
        "align": item.get("align") or "center", "position": item.get("position"),
        "font": item.get("font") or DEFAULT_FONT,
    }
    if (item.get("look") or "shadow") != "shadow":
        spec["look"] = item["look"]
    if item.get("lit"):
        spec["lit"] = True
    if item.get("even"):
        spec["even"] = True
    return hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def _font_size(item: dict, height: int) -> int:
    """The text's size in output pixels (older documents carried it as ``size``)."""
    px = item.get("font_size") or item.get("size")
    return int(px) if px else max(8, round(0.052 * height))


def ensure_text_images(timeline: dict, cache_dir: Path) -> None:
    """Render every text item's picture into cache_dir (if missing) and set item["image"].

    Also sets where the words landed: ``image.bbox`` (the rect of the words in output pixels)
    and ``position`` (the center of that rect as fractions of the frame).
    """
    cache_dir = Path(cache_dir)
    width, height = int(timeline["width"]), int(timeline["height"])
    for track in timeline.get("tracks") or []:
        for item in track.get("items") or []:
            if item.get("kind") != "text" or item.get("draw") == "doodla":
                continue  # words drawn the new way are frames (productions.frames)
            done = item.get("image") or {}
            if done.get("bbox") and done.get("key") and text_image_path(cache_dir, done["key"]).is_file():
                continue
            key = text_key(item, width, height)
            box = layout_box(item, width, height)
            path = text_image_path(cache_dir, key)
            if not path.is_file():
                cache_dir.mkdir(parents=True, exist_ok=True)
                image = render_text_image(item, width, height)
                tmp = path.with_suffix(f".{os.getpid()}.tmp")
                image.save(tmp, format="PNG", optimize=False, compress_level=3)
                os.replace(tmp, path)
            item["image"] = {"key": key, "width": width, "height": height, "bbox": box}
            item["position"] = [round((box["x"] + box["w"] / 2) / width, 4), round((box["y"] + box["h"] / 2) / height, 4)]


# ---- drawing -------------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _font(name: str, size: int):
    from PIL import ImageFont

    files = _font_files()
    path = files.get(name) or files.get(DEFAULT_FONT)
    if path is None:
        return ImageFont.load_default(size=size)
    return ImageFont.truetype(str(path), size=size)


@lru_cache(maxsize=64)
def _missing_mask(name: str, size: int) -> bytes:
    """What the font draws for a character it has no glyph for."""
    f = _font(name, size)
    return _mask_bytes(f, "\U000F0000")


def _mask_bytes(font, ch: str) -> bytes:
    try:
        m = font.getmask(ch)
        return bytes(m.size) + bytes(m)
    except Exception:
        return b""


@lru_cache(maxsize=4096)
def _has_glyph(name: str, size: int, ch: str) -> bool:
    if ch.isspace() or ord(ch) < 0x250:
        return True
    return _mask_bytes(_font(name, size), ch) != _missing_mask(name, size)


def _font_for(ch: str, name: str, size: int) -> str:
    if _has_glyph(name, size, ch):
        return name
    for fb in FALLBACK_FONTS:
        if fb != name and fb in _font_files() and _has_glyph(fb, size, ch):
            return fb
    return name


def _runs(line: str, name: str, size: int) -> list[tuple[str, str]]:
    """Split a line into (font name, text) runs so each character has a font that can draw it."""
    runs: list[tuple[str, str]] = []
    for ch in line:
        f = _font_for(ch, name, size) if not ch.isspace() else (runs[-1][0] if runs else name)
        if runs and runs[-1][0] == f:
            runs[-1] = (f, runs[-1][1] + ch)
        else:
            runs.append((f, ch))
    return runs


def _width(line: str, name: str, size: int) -> float:
    return sum(_font(f, size).getlength(t) for f, t in _runs(line, name, size))


def _is_wide(ch: str) -> bool:
    o = ord(ch)
    return (0x2E80 <= o <= 0x9FFF) or (0xAC00 <= o <= 0xD7AF) or (0xF900 <= o <= 0xFAFF) or (0xFF00 <= o <= 0xFFEF) \
        or (0x3000 <= o <= 0x30FF)


def _tokens(paragraph: str) -> list[str]:
    """Break points: words with their trailing spaces; each wide (CJK) character on its own."""
    out: list[str] = []
    cur = ""
    for ch in paragraph:
        if _is_wide(ch):
            if cur:
                out.append(cur)
                cur = ""
            out.append(ch)
        elif ch == " " and cur and not cur.endswith(" "):
            cur += ch
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


def wrap_lines(text: str, name: str, size: int, max_width: float) -> list[str]:
    lines: list[str] = []
    for paragraph in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cur = ""
        for tok in _tokens(paragraph):
            trial = cur + tok
            if not cur or _width(trial.rstrip(), name, size) <= max_width:
                cur = trial
                continue
            lines.append(cur.rstrip())
            cur = tok
        # A single token wider than the line breaks by character.
        while cur and _width(cur.rstrip(), name, size) > max_width and len(cur) > 1:
            cut = len(cur) - 1
            while cut > 1 and _width(cur[:cut], name, size) > max_width:
                cut -= 1
            lines.append(cur[:cut])
            cur = cur[cut:].lstrip()
        lines.append(cur.rstrip())
    return lines


def even_lines(text: str, name: str, size: int, max_width: float) -> list[str]:
    """The same number of lines, as alike in length as they can be: no last word alone on its line."""
    lines: list[str] = []
    for paragraph in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        best = wrap_lines(paragraph, name, size, max_width)
        if len(best) > 1:
            low, high = max_width / len(best) * 0.8, max_width
            while high - low > size * 0.1:
                middle = (low + high) / 2
                trial = wrap_lines(paragraph, name, size, middle)
                # Narrower than its longest word, a line would break inside it.
                if len(trial) == len(best) and " ".join(trial).split() == paragraph.split():
                    best, high = trial, middle
                else:
                    low = middle
        lines += best
    return lines


def _rgb(color: str) -> tuple[int, int, int]:
    s = (color or "#FFFFFF").lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return 255, 255, 255


def _layout(item: dict, width: int, height: int):
    """``(lines, widths, left, top, block width, block height, size, font name, align)``."""
    style = item.get("style") or "caption"
    size = _font_size(item, height)
    name = item.get("font") or DEFAULT_FONT
    if name not in _font_files():
        name = DEFAULT_FONT
    align = item.get("align") or "center"
    margin = MARGIN_X * width
    max_width = max(size, width - 2 * margin)
    lines = (even_lines if item.get("even") else wrap_lines)(item.get("text") or "", name, size, max_width)
    line_h = size * LINE_HEIGHT
    widths = [_width(line, name, size) for line in lines]
    block_w = max(widths or [0.0])
    block_h = line_h * len(lines)

    position = item.get("position")
    if position:
        cx, cy = float(position[0]) * width, float(position[1]) * height
        left, top = cx - block_w / 2, cy - block_h / 2
    elif style == "title":
        left, top = (width - block_w) / 2, (height - block_h) / 2
    elif style == "label":
        left, top = margin, LABEL_TOP * height
    else:
        left, top = (width - block_w) / 2, height - CAPTION_BOTTOM * height - block_h
        if align == "left":
            left = margin
        elif align == "right":
            left = width - margin - block_w
    return lines, widths, left, top, block_w, block_h, size, name, align


def layout_box(item: dict, width: int, height: int) -> dict:
    """The rect of the item's words in output pixels."""
    _, _, left, top, block_w, block_h, _, _, _ = _layout(item, width, height)
    return {"x": round(left, 2), "y": round(top, 2), "w": round(block_w, 2), "h": round(block_h, 2)}


def _draw_boxes(draw, lines, widths, left, top, block_w, size, align, back) -> None:
    """A box behind each line, as wide as its words; boxes of neighboring lines touch."""
    pad_x, pad_y = size * 0.34, size * 0.1
    line_h = size * LINE_HEIGHT
    for i, lw in enumerate(widths):
        if not lines[i].strip():
            continue
        x = left if align == "left" else left + block_w - lw if align == "right" else left + (block_w - lw) / 2
        y = top + i * line_h
        draw.rounded_rectangle((round(x - pad_x), round(y - pad_y), round(x + lw + pad_x), round(y + line_h + pad_y)),
                               radius=round(size * 0.22), fill=back + (255,))


def render_text_image(item: dict, width: int, height: int):
    """A transparent frame-sized RGBA picture of one text item."""
    from PIL import Image, ImageDraw, ImageFilter

    lines, widths, left, top, block_w, block_h, size, name, align = _layout(item, width, height)
    line_h = size * LINE_HEIGHT
    rgb = _rgb(item.get("color") or "#FFFFFF")
    fill = rgb + (255,)
    look = item.get("look") or "shadow"
    # What sets the words off: dark behind light ones, light behind dark ones.
    back = (12, 12, 14) if 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2] > 110 else (255, 255, 255)
    if look == "outline":
        stroke, edge = max(2, round(size * 0.11)), back + (255,)
    elif look == "box":
        stroke, edge = 0, None
    else:
        stroke, edge = max(1, round(size * 0.035)), (255, 255, 255, 90) if item.get("lit") else (0, 0, 0, 120)
    text_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(text_layer)
    if look == "box":
        _draw_boxes(draw, lines, widths, left, top, block_w, size, align, back)
    # Shadow: the same glyphs in black, blurred and nudged down.
    shadow_layer = Image.new("L", (width, height), 0)
    sdraw = ImageDraw.Draw(shadow_layer)
    offset = max(1, round(size * 0.04))
    for i, line in enumerate(lines):
        lw = widths[i]
        if align == "left":
            x = left
        elif align == "right":
            x = left + block_w - lw
        else:
            x = left + (block_w - lw) / 2
        # Baseline-anchored so runs in different fonts share one baseline.
        y = top + i * line_h + size * 0.95
        for fname, run in _runs(line, name, size):
            font = _font(fname, size)
            draw.text((x, y), run, font=font, fill=fill, anchor="ls", stroke_width=stroke,
                      stroke_fill=edge)
            sdraw.text((x, y + offset), run, font=font, fill=170, anchor="ls", stroke_width=stroke)
            x += font.getlength(run)
    if look != "shadow":
        return text_layer
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(max(1.0, size * 0.08)))
    shadow = Image.new("RGBA", (width, height), (255, 255, 255, 0) if item.get("lit") else (0, 0, 0, 0))
    shadow.putalpha(shadow_layer.point(lambda v: v // 2) if item.get("lit") else shadow_layer)
    return Image.alpha_composite(shadow, text_layer)
