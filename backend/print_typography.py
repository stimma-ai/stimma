"""Print-specific line breaking for doodla 0.2's Unicode word wrapper."""

import functools
import inspect
import re

# Doodla already applies Unicode line breaking (including Japanese brackets
# and punctuation). Tailor its break opportunities with Unicode WORD JOINER
# so shaping, box fitting, nonrectangular flows and alignment stay native.
_JOIN = "\u2060"
_KOREAN = re.compile(r"[가-힣ㄱ-ㆎ]")
_KANA = re.compile(r"[ぁ-ヿ]")
_JAPANESE_RUN = re.compile(r"[一-鿿々]+|[ァ-ヺー]+")
_NO_START = frozenset("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶー々ゝゞヽヾ、。，．！？：；）］】｝」』〉》〕…・")
_NO_END = frozenset("（［【｛「『〈《〔")


def _protect(text, lang, width, size):
    boundaries = set()
    if _KOREAN.search(text):
        for word in re.finditer(r"\S+", text):
            if _KOREAN.search(word.group()):
                boundaries.update(range(word.start() + 1, word.end()))
    if _KANA.search(text) or lang.startswith("ja"):
        # Keep short compounds and katakana names intact when the box has
        # room. Longer runs still have the normal Japanese break points.
        if isinstance(width, (int, float)) and isinstance(size, (int, float)):
            for run in _JAPANESE_RUN.finditer(text):
                start, end = run.span()
                while start and text[start - 1] in _NO_END:
                    start -= 1
                while end < len(text) and text[end] in _NO_START:
                    end += 1
                if (end - start) * size <= width:
                    boundaries.update(range(run.start() + 1, run.end()))
        for i in range(1, len(text)):
            if text[i] in _NO_START or text[i - 1] in _NO_END:
                if not (text[i].isspace() or text[i - 1].isspace()):
                    boundaries.add(i)
    if not boundaries:
        return text
    return "".join((_JOIN if i in boundaries else "") + c for i, c in enumerate(text))


def _wrap(fn):
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        params = bound.arguments
        key = "text_val" if "text_val" in params else "text"
        text = params[key]
        options = params.get("options", params)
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
        size = options.get("font_size") or (canvas.text_size() if canvas is not None else 12)
        protected = _protect(text, lang or "", width, size)
        if protected == text:
            return fn(*args, **kwargs)
        params[key] = protected
        result = fn(*bound.args, **bound.kwargs)
        # Layout and outline clients index into the original string.
        if isinstance(result, dict):
            for line in result.get("lines", []):
                line["text"] = line["text"].replace(_JOIN, "")
            if "glyphs" in result:
                offsets = []
                index = 0
                for char in protected:
                    offsets.append(index)
                    index += char != _JOIN
                result["glyphs"] = [g for g in result["glyphs"] if g.get("text") != _JOIN]
                for glyph in result["glyphs"]:
                    if "index" in glyph:
                        glyph["index"] = offsets[glyph["index"]]
        return result

    return wrapped


def install_print_wrapping(dd):
    """Install once in the disposable render worker, before program imports."""
    for owner, names in (
        (dd, ("text_layout", "text_paths", "text_field")),
        (dd.Canvas, ("text", "text_layout", "text_paths", "text_field", "text_bounds")),
        (dd.Layer, ("text",)),
    ):
        for name in names:
            wrapped = _wrap(getattr(owner, name))
            setattr(owner, name, wrapped)
            if "_" in name:
                setattr(owner, "text" + name.split("_")[1].title(), wrapped)
