"""Print-specific line breaking for doodla 0.2's Unicode word wrapper."""

import functools
import inspect
import re

from doodla import _facts_text

# Fixed boxes break on measured glyph clusters. For variable-width shapes
# and auto-fitting, WORD JOINER tailors the native break opportunities.
_JOIN = "\u2060"
_KOREAN = re.compile(r"[가-힣ㄱ-ㆎᄀ-ᇿꥠ-꥿ힰ-퟿]")
_CJK = re.compile(r"[一-鿿ぁ-ヿ々、。！？「」～〜]")
_KANA = re.compile(r"[ぁ-ヿ]")
_JAPANESE_RUN = re.compile(r"[一-鿿々]+|[ァ-ヺー]+")
_NO_START = frozenset("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶー々ゝゞヽヾ、。，．！？：；）］】｝」』〉》〕…・～〜")
_NO_END = frozenset("（［【｛「『〈《〔")


def _protect(text, lang, width, advances):
    boundaries = set()
    if _KOREAN.search(text):
        for word in re.finditer(r"\S+", text):
            if _KOREAN.search(word.group()):
                boundaries.update(range(word.start() + 1, word.end()))
    if _KANA.search(text) or lang.startswith("ja"):
        # Keep short compounds and katakana names intact when the box has
        # room. Longer runs still have the normal Japanese break points.
        if isinstance(width, (int, float)):
            for run in _JAPANESE_RUN.finditer(text):
                start, end = run.span()
                while start and text[start - 1] in _NO_END:
                    start -= 1
                while end < len(text) and text[end] in _NO_START:
                    end += 1
                if sum(advances[start:end]) <= width:
                    boundaries.update(range(run.start() + 1, run.end()))
        for i in range(1, len(text)):
            if text[i] in _NO_START or text[i - 1] in _NO_END:
                if not (text[i].isspace() or text[i - 1].isspace()):
                    boundaries.add(i)
    return boundaries


def _boxed(text, width, protected, advances, clusters):
    """Break between shaped clusters. Return the source index for each output character."""
    pieces, offsets = [], []
    start = 0
    for paragraph in text.split("\n"):
        end = start + len(paragraph)
        line = start
        last = start
        used = 0
        for i in range(start, end):
            if i in clusters and i not in protected and i > line and (
                text[i - 1].isspace() or _CJK.search(text[i - 1:i + 1])
            ):
                last = i
            used += advances[i]
            if used > width + 1e-5 and last > line and not text[i].isspace():
                pieces.append(text[line:last].rstrip())
                offsets.extend(range(line, line + len(pieces[-1])))
                offsets.append(last)
                used -= sum(advances[line:last])
                line = last
        pieces.append(text[line:end])
        offsets.extend(range(line, end + 1))
        start = end + 1
    return "\n".join(pieces), offsets


def _wrap(fn, layout):
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        params = bound.arguments
        key = "text_val" if "text_val" in params else "text"
        text = params[key]
        options = params.setdefault("options", {}) if "options" in signature.parameters else params
        width = params.get("width")
        if not isinstance(text, str) or _JOIN in text or (width is None and options.get("inside") is None):
            return fn(*args, **kwargs)
        canvas = params.get("self")
        if not hasattr(canvas, "text_wrap"):
            canvas = None
        wrap = options.get("wrap") or (canvas.text_wrap() if canvas is not None else "word")
        if wrap != "word":
            return fn(*args, **kwargs)
        lang = options.get("lang") or (canvas.text_lang() if canvas is not None else "")
        if not (_KOREAN.search(text) or _KANA.search(text) or (lang or "").startswith("ja")):
            return fn(*args, **kwargs)

        style = {k: v for k, v in options.items() if k in (
            "font", "font_size", "weight", "style", "features", "axes", "tracking", "lang", "direction",
        )}
        measured = layout(canvas, text, **style) if canvas is not None else layout(text, **style)
        advances = [0.0] * len(text)
        clusters = set()
        for glyph in measured["glyphs"]:
            index = glyph["index"]
            advances[index] += glyph["advance"]
            clusters.add(index)
        boundaries = _protect(text, lang or "", width, advances) & clusters
        if not boundaries:
            return fn(*args, **kwargs)

        if isinstance(width, (int, float)) and options.get("inside") is None and options.get("fit", "none") == "none":
            params[key], offsets = _boxed(text, width, boundaries, advances, clusters)
            options["wrap"] = "none"
        else:
            # Let native fitting and shaped flows choose their own line widths.
            params[key] = "".join((_JOIN if i in boundaries else "") + c for i, c in enumerate(text))
            offsets = [i for i in range(len(text)) for _ in range(1 + (i in boundaries))]

        runs = _facts_text.runs_of(canvas) if canvas is not None else None
        count = len(runs) if runs is not None else 0
        result = fn(*bound.args, **bound.kwargs)
        if runs is not None and len(runs) > count:
            runs[-1]["text"] = text
        if isinstance(result, dict):
            for line in result.get("lines", []):
                line["text"] = line["text"].replace(_JOIN, "")
            if "glyphs" in result:
                result["glyphs"] = [g for g in result["glyphs"] if g.get("text") != _JOIN]
                for glyph in result["glyphs"]:
                    if "index" in glyph:
                        glyph["index"] = offsets[glyph["index"]]
        return result

    return wrapped


def install_print_wrapping(dd):
    """Install once in the disposable render worker, before program imports."""
    measure = dd.text_layout
    canvas_measure = dd.Canvas.text_layout
    for owner, names in (
        (dd, ("text_layout", "text_paths", "text_field")),
        (dd.Canvas, ("text", "text_layout", "text_paths", "text_field", "text_bounds")),
        (dd.Layer, ("text",)),
    ):
        for name in names:
            wrapped = _wrap(getattr(owner, name), canvas_measure if owner is dd.Canvas else measure)
            setattr(owner, name, wrapped)
            if "_" in name:
                setattr(owner, "text" + name.split("_")[1].title(), wrapped)
