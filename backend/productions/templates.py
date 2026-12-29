"""Templates: an opening title, lower third, quote, chapter title and end screen, made of ordinary parts.

A template is a function that declares a few parts (words, shapes, lines) with their looks and
motion, sized and placed for the frame. Every part is an ordinary item with an id of its own
(``<id>-title``, ``<id>-rule``, ...), so the person changes its words, look and timing like any
other, and the agent can change any part by its id. Nothing is baked into a picture. The parts
carry ``template`` ({"id", "name"}), so the editor removes and puts back a template as one.

A program can make its own the same way: a function that takes ``p`` and declares parts.

Pure on purpose: the program worker imports it beside ``program.py``.
"""

TEMPLATES = ("title", "lower_third", "quote", "chapter", "end")
NAMES = {"title": "Opening title", "lower_third": "Lower third", "quote": "Quote", "chapter": "Chapter title",
         "end": "End screen"}
# What each takes besides where and when, with what it starts with.
PARAMS = {
    "title": {"title": "Title", "subtitle": "", "accent": "#FFB000", "look": "plain", "font": None, "color": "#FFFFFF",
              "background": None},
    "lower_third": {"name": "Name", "role": "", "accent": "#FFB000", "look": None, "font": None, "color": None},
    "quote": {"quote": "Quote", "by": "", "accent": "#B5401F", "look": "editorial", "font": None, "color": "#FFFFFF",
              "background": None},
    "chapter": {"number": 1, "title": "Chapter", "accent": "#FFB000", "look": "bold_condensed", "font": None,
                "color": "#FFFFFF", "background": None},
    "end": {"title": "Thanks for watching", "action": "", "link": "", "accent": "#FFB000", "look": "plain",
            "font": None, "color": "#FFFFFF", "icon": None, "background": None},
}


# The parts each is made of, by name (the ids are ``<id>-<part>``).
PARTS = {"title": ("background", "title", "rule", "subtitle"), "lower_third": ("bar",),
         "quote": ("background", "marks", "quote", "by"), "chapter": ("background", "number", "rule", "title"),
         "end": ("background", "icon", "title", "action", "link")}


class TemplateError(ValueError):
    pass


def params_of(name, given, what):
    if name not in TEMPLATES:
        raise TemplateError(f"{what}: there is no template {name!r}; templates: {', '.join(TEMPLATES)}")
    unknown = set(given) - set(PARAMS[name])
    if unknown:
        raise TemplateError(f"{what}: the {NAMES[name].lower()} has no {', '.join(sorted(unknown))}; "
                            f"it takes: {', '.join(PARAMS[name])}")
    out = dict(PARAMS[name])
    out.update({k: v for k, v in given.items() if v is not None})
    return out


def build(p, id, name, when, params, without=()):
    """Declare the parts of template `name`, except those named in `without`; returns them by part name."""
    a = params
    tag = {"template": {"id": id, "name": name}}
    parts = {}
    left_out = set(without)
    text_kw = {k: a[k] for k in ("look", "font") if a.get(k)}
    color = a.get("color")

    def text(part, words, **kw):
        if not words or part in left_out:
            return None
        kw = {**text_kw, **({"color": color} if color else {}), **kw}
        parts[part] = p.text(f"{id}-{part}", words, label=kw.pop("label", None), **when, **kw)
        parts[part]._d.update(tag, part=part)
        return parts[part]

    def graphic(part, make, *args, **kw):
        if part in left_out:
            return None
        parts[part] = make(f"{id}-{part}", *args, **when, **kw)
        parts[part]._d.update(tag, part=part)
        return parts[part]

    if a.get("background"):
        graphic("background", p.shape, "rect", box=(0, 0, 1, 1), fill=a["background"], enter="fade", exit="fade")
    if name == "title":
        text("title", a["title"], style="title", size=round(p.height * 0.11), position=(0.5, 0.46),
             enter={"kind": "slide", "dur": 0.6, "from": "down"}, exit="fade", label="Title")
        graphic("rule", p.shape, "rect", box=(0.44, 0.555, 0.12, 0.006), fill=a["accent"],
                enter={"kind": "draw", "dur": 0.5, "delay": 0.25}, motion={"scale": [(0.0, 0.0), (0.7, 1.0, "out")]},
                exit="fade")
        text("subtitle", a["subtitle"], style="caption", size=round(p.height * 0.042), position=(0.5, 0.62),
             caps=True, tracking=160, weight=500, shadow=False, enter={"kind": "fade", "dur": 0.6, "delay": 0.35},
             exit="fade", label="Subtitle")
    elif name == "lower_third":
        kw = {k: a[k] for k in ("look", "font", "color") if a.get(k)}
        graphic("bar", p.lower_third, a["name"], a["role"], accent=a["accent"],
                enter={"kind": "wipe", "dur": 0.6}, exit={"kind": "fade", "dur": 0.4}, **kw)
    elif name == "quote":
        text("marks", "\u201C", style="title", size=round(p.height * 0.45), position=(0.12, 0.32), color=a["accent"],
             shadow=False, enter={"kind": "pop", "dur": 0.5}, exit="fade", label="Quote marks")
        text("quote", a["quote"], style="title", size=round(p.height * 0.075), position=(0.52, 0.45), wrap=0.72,
             enter={"kind": "words", "dur": 1.2, "delay": 0.2}, exit="fade", label="Quote")
        text("by", ("\u2014 " + a["by"]) if a["by"] else "", style="caption", size=round(p.height * 0.04),
             position=(0.52, 0.72), weight=500, italic=False, enter={"kind": "fade", "dur": 0.6, "delay": 1.0},
             exit="fade", label="Who said it")
    elif name == "chapter":
        text("number", f"{int(a['number']):02d}", style="title", size=round(p.height * 0.22), position=(0.5, 0.38),
             color=a["accent"], enter={"kind": "spread", "dur": 0.7}, exit="fade", label="Number")
        graphic("rule", p.shape, "rect", box=(0.3, 0.535, 0.4, 0.004), fill=a.get("color") or "#FFFFFF",
                enter={"kind": "fade", "dur": 0.4, "delay": 0.3}, motion={"scale": [(0.0, 0.0), (0.8, 1.0, "out")]},
                exit="fade")
        text("title", a["title"], style="title", size=round(p.height * 0.08), position=(0.5, 0.64),
             enter={"kind": "slide", "dur": 0.6, "delay": 0.3, "from": "up"}, exit="fade", label="Chapter title")
    elif name == "end":
        if a.get("icon"):
            graphic("icon", p.icon, a["icon"], box=(0.46, 0.18, 0.08, 0.14), color=a["accent"], enter="pop")
        text("title", a["title"], style="title", size=round(p.height * 0.09), position=(0.5, 0.45),
             enter="pop", exit="fade", label="Title")
        text("action", a["action"], style="caption", size=round(p.height * 0.045), position=(0.5, 0.6),
             look="pill", font=a.get("font"), color="#111114", box={"paint": a["accent"], "opacity": 1.0},
             enter={"kind": "slide", "dur": 0.5, "delay": 0.3}, exit="fade", label="What to do next")
        text("link", a["link"], style="caption", size=round(p.height * 0.036), position=(0.5, 0.72), weight=500,
             shadow=False, enter={"kind": "fade", "dur": 0.5, "delay": 0.5}, exit="fade", label="Link")
    return parts
