"""Graphic elements on a video: shapes, arrows, callouts, lower thirds, icons, counters, progress bars
and captions that follow a voice.

An element is a plain dict of settings with its ``type``. Places are fractions of the frame (x across,
y down); line widths and glow sizes are fractions of the frame's short side, so an element keeps its
look at any size. Each type's settings, their defaults and limits are below, and every value is
checked here before anything is drawn.

Pure on purpose: the program worker imports it beside ``program.py`` on every run.
"""

import math

try:
    from productions import looks
except ImportError:  # imported beside program.py
    import looks  # type: ignore

LINE_ENDS = ("none", "arrow", "arrow-solid", "circle", "circle-solid", "square", "square-solid", "bar")
CALLOUTS = ("circle", "highlight", "underline", "bracket", "spotlight")
SHAPES = ("rect", "rounded", "ellipse", "polygon", "star", "line")
CAPTION_MODES = ("highlight", "color", "pop", "plain")
ICONS = ("check", "cross", "arrow", "play", "star", "heart", "pin", "bolt", "plus", "dot", "info", "warning")

# Settings by type: name -> (default, kind, limits). Kinds: box, point, paint, paint?, color, number, int, bool,
# choice:<a|b>, text, part:<stroke|glow|shadow>.
_COMMON = {"glow": (None, "part:glow", None), "shadow": (None, "part:shadow", None)}
TYPES = {
    "shape": {"shape": ("rect", "choice", SHAPES), "box": ((0.35, 0.35, 0.3, 0.3), "box", None),
              "fill": ("#FFFFFF", "paint?", None), "stroke": (None, "part:stroke", None),
              "radius": (0.25, "number", (0.0, 1.0)), "sides": (6, "int", (3, 24)), "hand": (False, "bool", None)},
    "arrow": {"start": ((0.3, 0.6), "point", None), "end": ((0.6, 0.4), "point", None),
              "bend": (0.0, "number", (-1.0, 1.0)), "color": ("#FFFFFF", "paint", None),
              "width": (0.008, "number", (0.001, 0.08)), "head": ("arrow-solid", "choice", LINE_ENDS),
              "tail": ("none", "choice", LINE_ENDS), "hand": (False, "bool", None)},
    "callout": {"kind": ("circle", "choice", CALLOUTS), "box": ((0.4, 0.4, 0.2, 0.2), "box", None),
                "color": ("#FFD84D", "paint", None), "width": (0.007, "number", (0.001, 0.08)),
                "hand": (True, "bool", None), "dim": (0.6, "number", (0.0, 1.0))},
    "lower_third": {"name": ("", "text", None), "role": ("", "text", None), "box": ((0.06, 0.74, 0.5, 0.14), "box", None),
                    "accent": ("#FFB000", "paint", None), "panel": ("#111114", "paint?", None),
                    "panel_opacity": (0.82, "number", (0.0, 1.0)), "side": ("left", "choice", ("left", "right"))},
    "icon": {"name": ("check", "choice", ICONS), "svg": (None, "svg", None), "box": ((0.45, 0.4, 0.1, 0.18), "box", None),
             "color": ("#FFFFFF", "paint", None)},
    "counter": {"start": (0.0, "number", (-1e12, 1e12)), "end": (100.0, "number", (-1e12, 1e12)),
                "decimals": (0, "int", (0, 4)), "prefix": ("", "text", None), "suffix": ("", "text", None),
                "separator": (True, "bool", None), "at": ((0.5, 0.5), "point", None)},
    "progress": {"box": ((0.2, 0.86, 0.6, 0.02), "box", None), "color": ("#FFFFFF", "paint", None),
                 "track": ("#FFFFFF", "paint?", None), "track_opacity": (0.25, "number", (0.0, 1.0)),
                 "radius": (1.0, "number", (0.0, 1.0)), "value": (1.0, "number", (0.0, 1.0)),
                 "steps": (0, "int", (0, 20))},
    "program": {"source": ("", "program", None), "props": ({}, "props", None), "box": ((0.0, 0.0, 1.0, 1.0), "box", None),
                "moving": (False, "bool", None), "rate": (12, "int", (1, 60))},
    # With `ends`, words said after a pause are a group of their own, and nothing is shown while it is quiet.
    "captions": {"words": ((), "words", None), "times": ((), "times", None), "ends": ((), "times", None), "group": (4, "int", (1, 12)),
                 "mode": ("highlight", "choice", CAPTION_MODES), "accent": ("#FFD84D", "paint", None),
                 "at": ((0.5, 0.86), "point", None)},
}
PARTS = {
    "stroke": {"paint": "#FFFFFF", "width": 0.006},
    "glow": {"color": "#FF3FD8", "size": 0.02, "strength": 1.2},
    "shadow": {"color": "#000000", "opacity": 0.5, "blur": 0.01, "x": 0.0, "y": 0.006},
}
PART_LIMITS = {"width": (0.0, 0.08), "size": (0.001, 0.2), "strength": (0.1, 5.0), "opacity": (0.0, 1.0),
               "blur": (0.0, 0.1), "x": (-0.2, 0.2), "y": (-0.2, 0.2)}
# Types whose words are drawn in a text style (look=, font= and the rest, as for p.text).
WORDED = ("lower_third", "counter", "captions")
TYPE_NAMES = {"shape": "Shape", "arrow": "Arrow", "callout": "Callout", "lower_third": "Lower third", "icon": "Icon",
              "counter": "Counter", "progress": "Progress bar", "captions": "Captions", "program": "Drawing"}


CALLOUT_NAMES = {"circle": "Circle", "highlight": "Highlight", "underline": "Underline", "bracket": "Brackets", "spotlight": "Spotlight"}


def name_of(el):
    """What an element is called: a callout by what it does."""
    return CALLOUT_NAMES[el["kind"]] if el["type"] == "callout" else TYPE_NAMES[el["type"]]


class ElementError(ValueError):
    pass


def _num(v, what, limits=None):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ElementError(f"{what} must be a number, got {v!r}")
    v = float(v)
    if limits and not limits[0] <= v <= limits[1]:
        raise ElementError(f"{what} must be from {limits[0]:g} to {limits[1]:g}, got {v:g}")
    return round(v, 5)


def _part(name, v, base, what):
    if v is None or v is False:
        return None
    if v is True:
        v = {}
    if isinstance(v, str):
        v = {"paint" if name == "stroke" else "color": v}
    if not isinstance(v, dict):
        raise ElementError(f"{what} must be a dict of its settings, True, or False to turn it off; got {v!r}")
    out = dict(PARTS[name])
    if base:
        out.update(base)
    for k, x in v.items():
        if k not in PARTS[name]:
            raise ElementError(f"{what} has no {k}; its settings: {', '.join(PARTS[name])}")
        if k == "paint":
            out[k] = _paint(x, f"{what} {k}")
        elif k == "color":
            out[k] = _paint(x, f"{what} {k}", solid=True)
        else:
            out[k] = _num(x, f"{what} {k}", PART_LIMITS[k])
    return out


def _paint(v, what, solid=False):
    try:
        return looks.color(v, what) if solid else looks.paint(v, what)
    except looks.StyleError as exc:
        raise ElementError(str(exc)) from None


def _check(kind, v, limits, what, base=None):
    if kind == "box":
        if not isinstance(v, (list, tuple)) or len(v) != 4:
            raise ElementError(f"{what} must be (x, y, width, height) as fractions of the frame, got {v!r}")
        x, y, w, h = (_num(a, what) for a in v)
        if w <= 0 or h <= 0:
            raise ElementError(f"{what} must have a width and height above 0")
        return [x, y, w, h]
    if kind == "point":
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            raise ElementError(f"{what} must be (x, y) as fractions of the frame, got {v!r}")
        return [_num(v[0], what), _num(v[1], what)]
    if kind == "paint":
        return _paint(v, what)
    if kind == "paint?":
        return None if v is None or v is False else _paint(v, what)
    if kind == "number":
        return _num(v, what, limits)
    if kind == "int":
        return int(_num(v, what, limits))
    if kind == "bool":
        if not isinstance(v, bool):
            raise ElementError(f"{what} must be True or False, got {v!r}")
        return v
    if kind == "choice":
        if v not in limits:
            raise ElementError(f"{what} must be one of: {', '.join(limits)}; got {v!r}")
        return v
    if kind == "text":
        if not isinstance(v, str):
            raise ElementError(f"{what} must be words, got {v!r}")
        return v[:400]
    if kind == "svg":
        if v is None:
            return None
        if not isinstance(v, str) or "<svg" not in v or len(v) > 200_000:
            raise ElementError(f"{what} must be the text of an SVG file (<svg ...>...</svg>)")
        return v
    if kind == "words":
        if not isinstance(v, (list, tuple)) or not all(isinstance(w, str) for w in v):
            raise ElementError(f"{what} must be a list of words")
        return [w[:60] for w in v][:600]
    if kind == "times":
        if not isinstance(v, (list, tuple)) or not all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in v):
            raise ElementError(f"{what} must be a list of seconds")
        return [round(float(t), 4) for t in v][:600]
    if kind == "program":
        if not isinstance(v, str) or "@dd.program" not in v or len(v) > 200_000:
            raise ElementError(f"{what} must be the text of a doodla program (with @dd.program), as stimma.draw takes")
        return v
    if kind == "props":
        if not isinstance(v, dict) or not all(isinstance(k, str) for k in v):
            raise ElementError(f"{what} must be a dict of the program's settings")
        import json

        try:
            text = json.dumps(v)
        except (TypeError, ValueError):
            raise ElementError(f"{what} must hold only numbers, words, lists and dicts") from None
        if len(text) > 50_000:
            raise ElementError(f"{what} is too large")
        return json.loads(text)
    if kind.startswith("part:"):
        return _part(kind[5:], v, base, what)
    raise ElementError(f"{what}: unknown setting kind {kind}")


def defaults(type_):
    spec = {**TYPES[type_], **_COMMON}
    out = {"type": type_}
    for k, (d, kind, _) in spec.items():
        if kind.startswith("part:") and d is not None:
            d = dict(PARTS[kind[5:]], **d)
        out[k] = list(d) if isinstance(d, tuple) else d
    return out


def apply(element, given, what):
    """`given` (some settings) over `element` (a whole element). Raises ElementError for anything wrong."""
    if not isinstance(given, dict):
        raise ElementError(f"{what} must be a dict of settings, got {given!r}")
    type_ = element["type"]
    spec = {**TYPES[type_], **_COMMON}
    out = dict(element)
    for k, v in given.items():
        if k == "type":
            continue
        if k not in spec:
            raise ElementError(f"{what}: {TYPE_NAMES[type_].lower()} has no {k}; it has: {', '.join(spec)}")
        _, kind, limits = spec[k]
        out[k] = _check(kind, v, limits, f"{what} {k}", base=out.get(k) if kind.startswith("part:") else None)
    return out


def element_of(type_, given=None, hand=None, *, what="element"):
    """An element: its type's defaults, the program's settings, then the hand's (bad hand settings set aside)."""
    if type_ not in TYPES:
        raise ElementError(f"{what}: there is no element {type_!r}")
    el = defaults(type_)
    if given:
        el = apply(el, given, what)
    warnings = []
    if hand:
        if not isinstance(hand, dict):
            warnings.append(f"{what}: the hand-set settings are not usable and were set aside")
        else:
            for k, v in hand.items():
                try:
                    el = apply(el, {k: v}, what)
                except ElementError:
                    warnings.append(f"{what}: the hand-set {k} is not usable and was set aside")
    return el, warnings


def center(el):
    """The middle of an element, as fractions of the frame."""
    if "box" in el:
        x, y, w, h = el["box"]
        return x + w / 2, y + h / 2
    if el["type"] == "arrow":
        return (el["start"][0] + el["end"][0]) / 2, (el["start"][1] + el["end"][1]) / 2
    if "at" in el:
        return tuple(el["at"])
    return 0.5, 0.5


def placed(el, position=None, size=1.0):
    """The element moved so its middle is at `position` and grown by `size` about its middle."""
    if position is None and abs(size - 1.0) < 1e-9:
        return el
    cx, cy = center(el)
    nx, ny = position if position is not None else (cx, cy)
    out = dict(el)

    def at(p):
        return [round(nx + (p[0] - cx) * size, 5), round(ny + (p[1] - cy) * size, 5)]

    if "box" in el:
        x, y, w, h = el["box"]
        out["box"] = [round(nx - w * size / 2, 5), round(ny - h * size / 2, 5), round(w * size, 5), round(h * size, 5)]
    if el["type"] == "arrow":
        out["start"], out["end"] = at(el["start"]), at(el["end"])
    if "at" in el:
        out["at"] = [round(nx, 5), round(ny, 5)]
    return out


# Icons: SVG path data in a 24x24 box, drawn from plain shapes.
ICON_PATHS = {
    "check": "M4 12.5 L9.5 18 L20 6.5",
    "cross": "M5 5 L19 19 M19 5 L5 19",
    "arrow": "M4 12 L19 12 M13 6 L19 12 L13 18",
    "play": "M7 4.5 L19.5 12 L7 19.5 Z",
    "star": "M12 2.5 L14.9 8.6 L21.5 9.4 L16.6 13.9 L17.9 20.5 L12 17.2 L6.1 20.5 L7.4 13.9 L2.5 9.4 L9.1 8.6 Z",
    "heart": "M12 20.5 C5 15.5 2.5 12 2.5 8.5 C2.5 5.5 4.8 3.5 7.4 3.5 C9.4 3.5 11 4.7 12 6.4 C13 4.7 14.6 3.5 16.6 3.5 "
             "C19.2 3.5 21.5 5.5 21.5 8.5 C21.5 12 19 15.5 12 20.5 Z",
    "pin": "M12 22 C12 22 5 14.5 5 9.5 C5 5.4 8.1 2.5 12 2.5 C15.9 2.5 19 5.4 19 9.5 C19 14.5 12 22 12 22 Z "
           "M12 6.5 C10.3 6.5 9 7.8 9 9.5 C9 11.2 10.3 12.5 12 12.5 C13.7 12.5 15 11.2 15 9.5 C15 7.8 13.7 6.5 12 6.5 Z",
    "bolt": "M13.5 2 L4.5 13.5 L11 13.5 L10 22 L19.5 10 L13 10 Z",
    "plus": "M12 4 L12 20 M4 12 L20 12",
    "dot": "M12 6 C15.3 6 18 8.7 18 12 C18 15.3 15.3 18 12 18 C8.7 18 6 15.3 6 12 C6 8.7 8.7 6 12 6 Z",
    "info": "M12 2.5 C17.2 2.5 21.5 6.8 21.5 12 C21.5 17.2 17.2 21.5 12 21.5 C6.8 21.5 2.5 17.2 2.5 12 C2.5 6.8 6.8 2.5 12 2.5 Z "
            "M11 10.5 L13 10.5 L13 17 L11 17 Z M11 7 L13 7 L13 9 L11 9 Z",
    "warning": "M12 2.5 L22 20.5 L2 20.5 Z M11 9 L13 9 L13 15 L11 15 Z M11 16.5 L13 16.5 L13 18.5 L11 18.5 Z",
}
# Icons drawn as lines rather than filled.
ICON_LINES = ("check", "cross", "arrow", "plus")
