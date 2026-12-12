"""Print-specific line breaking for doodla 0.2's Unicode word wrapper."""

import functools
import inspect
import re

from doodla import _facts_text

# Preserve native Unicode break opportunities and justification. Only tailor
# boundaries at shaped cluster starts, never inside a decomposed syllable.
_JOIN = "\u2060"
_KOREAN = re.compile(r"[가-힣ㄱ-ㆎᄀ-ᇿꥠ-꥿ힰ-퟿]")
_KANA = re.compile(r"[ぁ-ヿ]")
_JAPANESE_RUN = re.compile(r"[一-鿿々]+|[ァ-ヺー]+")
_NO_START = frozenset("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶー々ゝゞヽヾ、。，．！？：；）］】｝」』〉》〕…・～〜")
_NO_END = frozenset("（［【｛「『〈《〔")


def _protect(text, lang, width, advances, tracking):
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
                # A native line has no trailing tracking. A WORD JOINER
                # consumes one tracking interval despite having zero ink.
                extra = (len(run.group()) - 1) * tracking
                if sum(advances[start:end]) + extra <= width + 1e-5:
                    boundaries.update(range(run.start() + 1, run.end()))
        for i in range(1, len(text)):
            if text[i] in _NO_START or text[i - 1] in _NO_END:
                if not (text[i].isspace() or text[i - 1].isspace()):
                    boundaries.add(i)
    return boundaries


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
        # Canvas.text delegates to Layer.text with resolved options. Only
        # Canvas methods use the bound layout API, even on that second pass.
        if "options" not in signature.parameters:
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
        # Use the renderer's own soft breaks first, including slash breaks,
        # punctuation pairs and alignment. Measure without a height limit so
        # a clipped last line cannot hide an illegal break.
        style.update(width=width)
        for name in ("align", "inside", "hyphenate"):
            if name in options:
                style[name] = options[name]
        if options.get("fit", "none") != "none":
            style.update(fit=options["fit"], height=params.get("height"))

        def measure(value):
            return layout(canvas, value, **style) if canvas is not None else layout(value, **style)

        measured = measure(text)
        tracking = style.get("tracking", canvas.text_tracking() if canvas is not None else 0)
        tracking = (tracking or 0) * measured["font_size"] / 1000
        advances = [0.0] * len(text)
        clusters = set()
        for glyph in measured["glyphs"]:
            index = glyph["index"]
            advances[index] += glyph["advance"]
            clusters.add(index)
        boundaries = _protect(text, lang or "", width, advances, tracking) & clusters
        # Tracking gives even invisible joiners width. Protect only actual
        # bad breaks, then recheck because later lines may have shifted.
        joined = set()
        offsets = range(len(text))
        while len(joined) < len(boundaries):
            starts = {}
            for glyph in measured["glyphs"]:
                starts.setdefault(glyph["line"], offsets[glyph["index"]])
            broken = (boundaries - joined).intersection(starts.values())
            if not broken:
                break
            joined.update(broken)
            params[key] = "".join((_JOIN if i in joined else "") + c for i, c in enumerate(text))
            offsets = [i for i in range(len(text)) for _ in range(1 + (i in joined))]
            measured = measure(params[key])
        if not joined:
            return fn(*args, **kwargs)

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
