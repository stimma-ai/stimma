"""How video words look: the fonts by role, the named looks, and the style a text item carries.

A style is a plain dict of everything that sets how words are drawn: font, weight, paints, outline,
shadow, box, glow and the rest. A named look is a style to start from. A text item's style is
built in three layers, each over the one before: the look, what the program passed, and what was
changed by hand. Everything here is checked so that a bad value is reported, never drawn.

Sizes inside a style (an outline's width, a shadow's distance, a box's padding) are fractions of
the letters' size, so a style keeps its proportions when the words get bigger or smaller.

This module is pure on purpose: the program worker imports it beside ``program.py``, with only
``math`` allowed, on every run.
"""

import math

# ---- fonts ---------------------------------------------------------------------------------------

# Each family: its role, the weights it has (lowest, highest) and whether it has an italic. Families
# without an italic are slanted when italic is asked for. Kept in step with the font files the app
# bundles (doodla's own and ``render_fonts``); a test checks that every family here is installed.
FONT_ROLES = ("sans", "display", "serif", "condensed", "script", "mono", "rounded")
FONTS = {
    "Inter": ("sans", (100, 900), True),
    "Montserrat": ("sans", (100, 900), True),
    "Space Grotesk": ("sans", (300, 700), False),
    "Archivo Black": ("sans", (400, 400), False),
    "Liberation Sans": ("sans", (400, 700), True),
    "Playfair Display": ("display", (400, 900), True),
    "DM Serif Display": ("display", (400, 400), True),
    "Anton": ("display", (400, 400), False),
    "Bangers": ("display", (400, 400), False),
    "Fraunces": ("serif", (100, 900), True),
    "EB Garamond": ("serif", (400, 800), True),
    "Liberation Serif": ("serif", (400, 700), True),
    "Oswald": ("condensed", (200, 700), False),
    "Bebas Neue": ("condensed", (400, 400), False),
    "Great Vibes": ("script", (400, 400), False),
    "Dancing Script": ("script", (400, 700), False),
    "Pacifico": ("script", (400, 400), False),
    "Caveat": ("script", (400, 700), False),
    "Patrick Hand": ("script", (400, 400), False),
    "JetBrains Mono": ("mono", (100, 800), True),
    "Liberation Mono": ("mono", (400, 700), True),
    "Nunito": ("rounded", (200, 1000), True),
    "Fredoka": ("rounded", (300, 700), False),
    "Jua": ("rounded", (400, 400), False),
    "Zen Maru Gothic": ("rounded", (400, 400), False),
}
DEFAULT_FONT = "Inter"
# The font file names videos used before words were drawn this way, as (family, weight, italic).
OLD_FONTS = {
    "LiberationSans-Bold": ("Liberation Sans", 700, False), "LiberationSans-Regular": ("Liberation Sans", 400, False),
    "LiberationSans-BoldItalic": ("Liberation Sans", 700, True), "LiberationSans-Italic": ("Liberation Sans", 400, True),
    "LiberationSerif-Bold": ("Liberation Serif", 700, False), "LiberationSerif-Regular": ("Liberation Serif", 400, False),
    "LiberationSerif-BoldItalic": ("Liberation Serif", 700, True), "LiberationSerif-Italic": ("Liberation Serif", 400, True),
    "LiberationMono-Bold": ("Liberation Mono", 700, False), "LiberationMono-Regular": ("Liberation Mono", 400, False),
    "LiberationMono-BoldItalic": ("Liberation Mono", 700, True), "LiberationMono-Italic": ("Liberation Mono", 400, True),
    "Bangers-Regular": ("Bangers", 400, False), "PatrickHand-Regular": ("Patrick Hand", 400, False),
    "Jua-Regular": ("Jua", 400, False), "ZenMaruGothic-Regular": ("Zen Maru Gothic", 400, False),
}
_ROLE_NAMES = {"sans": "Sans", "display": "Display", "serif": "Serif", "condensed": "Condensed",
               "script": "Script", "mono": "Mono", "rounded": "Rounded"}
WEIGHT_NAMES = {100: "Thin", 200: "Extra light", 300: "Light", 400: "Regular", 500: "Medium", 600: "Semibold",
                700: "Bold", 800: "Extra bold", 900: "Black", 1000: "Extra black"}


def font_catalog():
    """The fonts as a list for the editor and the agent: family, role, weights and italic."""
    return [{"family": f, "role": r, "role_name": _ROLE_NAMES[r], "weights": list(w), "italic": i}
            for f, (r, w, i) in FONTS.items()]


def font_weight(family, weight):
    """The nearest weight the family has."""
    lo, hi = FONTS.get(family, ("sans", (400, 700), False))[1]
    return int(min(max(int(round(weight)), lo), hi))


# ---- paints and colors ---------------------------------------------------------------------------

GRADIENT_DIRECTIONS = ("horizontal", "vertical", "diagonal")
# The image editor's gradients, by the same names.
GRADIENTS = {
    "sunset": ["#FF6B6B", "#FECA57", "#FF9FF3"], "ocean": ["#0ABDE3", "#10AC84", "#48DBFB"],
    "purple": ["#A55EEA", "#5F27CD", "#341F97"], "fire": ["#F9CA24", "#F0932B", "#EB4D4B"],
    "neon_pink": ["#FD79A8", "#E84393", "#6C5CE7"], "mint": ["#00B894", "#55EFC4", "#81ECEC"],
    "gold": ["#F1C40F", "#E67E22", "#D35400"], "rainbow": ["#E74C3C", "#F39C12", "#2ECC71", "#3498DB", "#9B59B6"],
    "cosmic": ["#0F0C29", "#302B63", "#24243E"], "peach": ["#FFECD2", "#FCB69F", "#FF9A9E"],
    "arctic": ["#E0EAFC", "#CFDEF3", "#A8C0FF"], "lime": ["#A8E063", "#56AB2F", "#1D976C"],
}
AUTO = "auto"


class StyleError(ValueError):
    pass


def color(value, what, *, auto=False):
    """``"#RRGGBB"`` (upper case), from #RGB or #RRGGBB; ``"auto"`` where allowed."""
    if auto and value == AUTO:
        return AUTO
    if not isinstance(value, str):
        raise StyleError(f"{what} must be a color like \"#1A2B3C\", got {value!r}")
    s = value.strip()
    hexdigits = "0123456789abcdefABCDEF"
    if s.startswith("#") and len(s) == 4 and all(c in hexdigits for c in s[1:]):
        s = "#" + "".join(c * 2 for c in s[1:])
    if not (s.startswith("#") and len(s) == 7 and all(c in hexdigits for c in s[1:])):
        raise StyleError(f"{what} must be a color like \"#1A2B3C\", got {value!r}")
    return s.upper()


def paint(value, what, *, auto=False):
    """A color, or a gradient: ``{"colors": [two to five colors], "direction": "horizontal"}``.

    A gradient may also be named: ``{"gradient": "sunset"}``.
    """
    if isinstance(value, str):
        return color(value, what, auto=auto)
    if not isinstance(value, dict):
        raise StyleError(f"{what} must be a color like \"#1A2B3C\" or a gradient "
                         f"{{\"colors\": [\"#FF6B6B\", \"#FECA57\"]}}, got {value!r}")
    unknown = set(value) - {"colors", "direction", "gradient"}
    if unknown:
        raise StyleError(f"{what}: a gradient has colors, direction (or gradient for a named one), not {', '.join(sorted(unknown))}")
    if "gradient" in value:
        name = value["gradient"]
        if name not in GRADIENTS:
            raise StyleError(f"{what}: there is no gradient {name!r}; gradients: {', '.join(GRADIENTS)}")
        colors = list(GRADIENTS[name])
    else:
        colors = value.get("colors")
        if not isinstance(colors, (list, tuple)) or not 2 <= len(colors) <= 5:
            raise StyleError(f"{what}: a gradient needs two to five colors, got {colors!r}")
        colors = [color(c, f"{what} color") for c in colors]
    direction = value.get("direction", "horizontal")
    if direction not in GRADIENT_DIRECTIONS:
        raise StyleError(f"{what}: direction must be one of {', '.join(GRADIENT_DIRECTIONS)}, got {direction!r}")
    return {"colors": colors, "direction": direction}


def first_color(p):
    """The color a paint shows most of: itself, or a gradient's first color."""
    return p["colors"][0] if isinstance(p, dict) else p


def rgb(hex_color):
    s = (hex_color or "#FFFFFF").lstrip("#")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def is_dark(c):
    r, g, b = rgb(c)
    return 0.299 * r + 0.587 * g + 0.114 * b <= 110


def contrast_for(fill):
    """What sets words in this paint off from a picture: near black behind light ones, white behind dark."""
    return "#FFFFFF" if is_dark(first_color(fill)) else "#0C0C0E"


# ---- the style -----------------------------------------------------------------------------------

# Every part of a style, with what it is when nothing sets it.
BASE = {
    "font": DEFAULT_FONT, "weight": 700, "italic": False, "caps": False,
    "tracking": 0, "line_height": 1.2, "wrap": 0.88,
    "fill": "#FFFFFF",
    "stroke": None, "shadow": None, "box": None, "glow": None, "long_shadow": None,
    "knockout": False, "emphasis": [],
}
# Each part that is itself a set of settings, with its settings' defaults and limits.
PARTS = {
    # width: of the letters' size; behind: under the letters, so only its outer half shows.
    "stroke": {"paint": (AUTO, None), "width": (0.08, (0.0, 0.5)), "behind": (True, None)},
    # blur, x, y: of the letters' size.
    "shadow": {"color": (AUTO, None), "opacity": (0.55, (0.0, 1.0)), "blur": (0.08, (0.0, 1.0)),
               "x": (0.0, (-1.0, 1.0)), "y": (0.04, (-1.0, 1.0))},
    # padding: of the letters' size; radius: 0 square to 1 fully round; lines: a box around each line.
    "box": {"paint": (AUTO, None), "opacity": (0.75, (0.0, 1.0)), "padding": (0.35, (0.0, 2.0)),
            "radius": (0.35, (0.0, 1.0)), "lines": (True, None)},
    # size: how far the light reaches, of the letters' size.
    "glow": {"color": ("#FF3FD8", None), "size": (0.4, (0.05, 2.0)), "strength": (1.2, (0.1, 5.0))},
    # length: of the letters' size; angle: degrees, 0 to the right, 90 straight down.
    "long_shadow": {"color": (AUTO, None), "length": (0.6, (0.0, 4.0)), "angle": (45.0, (-180.0, 360.0)),
                    "fade": (0.0, (0.0, 1.0))},
}
_PAINT_SETTINGS = {"paint"}
_COLOR_SETTINGS = {"color"}
EMPHASIS_KEYS = ("words", "fill", "weight", "italic", "font", "highlight")
MAX_EMPHASIS = 12

LOOKS = {
    "plain": {"weight": 700, "shadow": {}},
    "pill": {"weight": 700, "box": {"radius": 1.0, "padding": 0.38, "opacity": 0.78}},
    "outline": {"weight": 800, "stroke": {"width": 0.12}},
    "neon": {"weight": 600, "fill": "#FFFFFF", "glow": {}},
    "lower_third": {"weight": 700, "box": {"paint": "#111114", "opacity": 0.86, "radius": 0.12, "padding": 0.42}},
    "editorial": {"font": "Fraunces", "weight": 400, "italic": True, "line_height": 1.08, "tracking": -10,
                  "shadow": {"opacity": 0.35, "blur": 0.12, "y": 0.02}},
    "bold_condensed": {"font": "Oswald", "weight": 700, "caps": True, "tracking": 20, "line_height": 1.02,
                       "shadow": {"opacity": 0.45}},
    "poster": {"font": "Anton", "weight": 400, "caps": True, "line_height": 1.0,
               "long_shadow": {"length": 0.5}},
}
LOOK_NAMES = {"plain": "Plain", "pill": "Pill", "outline": "Outline", "neon": "Neon", "lower_third": "Lower third",
              "editorial": "Editorial", "bold_condensed": "Bold condensed", "poster": "Poster"}
# What the looks were called before.
OLD_LOOKS = {"shadow": "plain", "box": "pill"}
DEFAULT_LOOK = "plain"
# Where a look puts words of a style when nothing else does.
LOOK_ALIGN = {"lower_third": "left"}


def look_name(value):
    """The look's name today, from its name now or before; None when it is not a look."""
    if not isinstance(value, str):
        return None
    value = OLD_LOOKS.get(value, value)
    return value if value in LOOKS else None


def _number(value, what, limits):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise StyleError(f"{what} must be a number, got {value!r}")
    lo, hi = limits
    if not lo <= value <= hi:
        raise StyleError(f"{what} must be from {lo:g} to {hi:g}, got {value:g}")
    return round(float(value), 4)


def _part(name, value, base, what):
    """A part's settings over `base` (its defaults, or what an earlier layer set). None turns it off."""
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    if name == "stroke" and isinstance(value, (str, dict)) and (isinstance(value, str) or "colors" in value or "gradient" in value):
        value = {"paint": value}
    if not isinstance(value, dict):
        raise StyleError(f"{what} must be a dict of its settings, True, or None to turn it off; got {value!r}")
    spec = PARTS[name]
    unknown = set(value) - set(spec)
    if unknown:
        raise StyleError(f"{what} has no {', '.join(sorted(unknown))}; its settings: {', '.join(spec)}")
    out = {k: d for k, (d, _) in spec.items()}
    if base:
        out.update(base)
    for k, v in value.items():
        default, limits = spec[k]
        sub = f"{what} {k}"
        if k in _PAINT_SETTINGS:
            out[k] = paint(v, sub, auto=True)
        elif k in _COLOR_SETTINGS:
            out[k] = color(v, sub, auto=True)
        elif isinstance(default, bool):
            if not isinstance(v, bool):
                raise StyleError(f"{sub} must be True or False, got {v!r}")
            out[k] = v
        else:
            out[k] = _number(v, sub, limits)
    return out


def _emphasis(value, what, fonts=None):
    if not isinstance(value, (list, tuple)):
        value = [value]
    if len(value) > MAX_EMPHASIS:
        raise StyleError(f"{what}: at most {MAX_EMPHASIS} emphasized spans")
    out = []
    for n, e in enumerate(value):
        sub = f"{what}[{n}]"
        if isinstance(e, str):
            e = {"words": e}
        if not isinstance(e, dict) or not isinstance(e.get("words"), str) or not e["words"].strip():
            raise StyleError(f"{sub} must be {{\"words\": \"the words\", ...}} with the words to set apart, got {e!r}")
        unknown = set(e) - set(EMPHASIS_KEYS)
        if unknown:
            raise StyleError(f"{sub} has no {', '.join(sorted(unknown))}; it takes: {', '.join(EMPHASIS_KEYS)}")
        one = {"words": e["words"].strip()}
        if e.get("fill") is not None:
            one["fill"] = paint(e["fill"], f"{sub} fill")
        if e.get("highlight") is not None:
            one["highlight"] = paint(e["highlight"], f"{sub} highlight")
        if e.get("weight") is not None:
            one["weight"] = int(_number(e["weight"], f"{sub} weight", (100, 1000)))
        if e.get("italic") is not None:
            if not isinstance(e["italic"], bool):
                raise StyleError(f"{sub} italic must be True or False")
            one["italic"] = e["italic"]
        if e.get("font") is not None:
            one["font"] = _family(e["font"], f"{sub} font", fonts)[0]
        if len(one) == 1:
            one["fill"] = "#FFD84D"
        out.append(one)
    return out


def _family(value, what, fonts=None):
    """(family, weight from an old font name or None, italic from an old font name or None)."""
    if isinstance(value, str) and value in OLD_FONTS:
        return OLD_FONTS[value]
    known = fonts if fonts is not None else FONTS
    if not isinstance(value, str) or value not in known:
        raise StyleError(f"{what}: there is no font {value!r}; fonts: {', '.join(known)}")
    return value, None, None


def apply(style, given, what, fonts=None):
    """`given` (a partial style) laid over `style`. Raises StyleError for anything wrong."""
    if not isinstance(given, dict):
        raise StyleError(f"{what} must be a dict, got {given!r}")
    out = dict(style)
    unknown = set(given) - set(BASE)
    if unknown:
        raise StyleError(f"{what} has no {', '.join(sorted(unknown))}; a style has: {', '.join(BASE)}")
    for k, v in given.items():
        sub = f"{what} {k}"
        if k in PARTS:
            # A part set again keeps what the layer below set, unless it is turned off.
            out[k] = _part(k, v, out.get(k), sub)
        elif k == "font":
            out["font"], w, it = _family(v, sub, fonts)
            if w is not None and "weight" not in given:
                out["weight"] = w
            if it is not None and "italic" not in given:
                out["italic"] = it
        elif k == "weight":
            out["weight"] = int(_number(v, sub, (100, 1000)))
        elif k in ("italic", "caps", "knockout"):
            if not isinstance(v, bool):
                raise StyleError(f"{sub} must be True or False, got {v!r}")
            out[k] = v
        elif k == "tracking":
            out[k] = int(_number(v, sub, (-200, 1000)))
        elif k == "line_height":
            out[k] = _number(v, sub, (0.7, 3.0))
        elif k == "wrap":
            # Past the frame for words pulled larger than it on the picture, which keep their lines.
            out[k] = _number(v, sub, (0.05, 3.0))
        elif k == "fill":
            out[k] = paint(v, sub)
        elif k == "emphasis":
            out[k] = _emphasis(v, sub, fonts) if v else []
    return out


def look_style(look):
    """The whole style of a named look."""
    out = dict(BASE)
    return apply(out, LOOKS[look_name(look) or DEFAULT_LOOK], "look")


def style_of(look, given=None, hand=None, *, what="text", fonts=None):
    """The style of a text item: the look, then what the program gave, then the hand edits.

    Returns (style, warnings). A bad program value raises StyleError; a bad hand edit is set aside
    with a warning, because a stale edit must never stop the video from playing.
    """
    style = look_style(look)
    if given:
        style = apply(style, given, what, fonts)
    warnings = []
    if hand:
        if not isinstance(hand, dict):
            warnings.append(f"{what}: the hand-set style is not a set of settings and was set aside")
        else:
            for k, v in hand.items():
                try:
                    style = apply(style, {k: v}, what, fonts)
                except StyleError:
                    warnings.append(f"{what}: the hand-set {k} is not usable and was set aside")
    style["weight"] = font_weight(style["font"], style["weight"])
    return style, warnings


def resolved(style):
    """The style with every "auto" color worked out from the words' own paint, for drawing."""
    out = dict(style)
    back = contrast_for(style["fill"])
    for name, key in (("stroke", "paint"), ("box", "paint"), ("shadow", "color"), ("long_shadow", "color")):
        part = out.get(name)
        if part and part.get(key) == AUTO:
            part = dict(part)
            if name == "shadow":
                # A dark shadow under dark words only smears them: they get a light glow instead.
                part[key] = "#FFFFFF" if is_dark(first_color(style["fill"])) else "#000000"
            elif name == "long_shadow":
                r, g, b = rgb(first_color(style["fill"]))
                part[key] = "#{:02X}{:02X}{:02X}".format(int(r * 0.35), int(g * 0.35), int(b * 0.35))
            else:
                part[key] = back
            out[name] = part
    return out
