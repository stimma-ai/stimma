"""The library a production program is written against.

A production program renders nothing. It declares items and this library lays them out, so
running it yields a timeline document: tracks of items with stable ids, start times, source
windows, crops, boxes and transitions. The player and the renderer read only that document.

Two things feed a run besides the program's own text:

* Media facts. ``p.take(slot)`` returns the chosen take of a slot: its length, size, frame rate
  and named marks. The program computes from these, so choosing another take reshapes whatever
  depends on it.
* Hand edits. An edit is stored by item id and applied here, at the moment the item is
  declared, so everything the program computes afterwards already sees the edited value.

This module is self-contained on purpose: the worker imports only it (and ``math``) on every
run, so it must stay light. Nothing here touches files, the network or the app.
"""

import math
import sys

VIDEO_TRACKS = ("V2", "V1")
TRACK_ORDER = ("text", "V2", "V1", "audio")
TRANSITION_KINDS = ("cut", "dissolve", "wipe", "dip")
TEXT_STYLES = ("title", "caption", "label")
TEXT_ALIGNS = ("left", "center", "right")
FIT_MODES = ("fill", "fit")
# Text size in output pixels for each style, as a fraction of the frame height.
def _id_label(id):
    """A readable default name for an item: "street-food_stall" reads "Street food stall"."""
    words = str(id).replace("-", " ").replace("_", " ").strip()
    return (words[:1].upper() + words[1:]) if words else str(id)


def _words_label(text):
    first = str(text).strip().splitlines()[0] if str(text).strip() else ""
    return first if len(first) <= 40 else first[:39].rstrip() + "\u2026"


STYLE_SIZES = {"title": 0.085, "caption": 0.052, "label": 0.036}
DEFAULT_FONT = "LiberationSans-Bold"
# Override keys each item kind honors. Anything else is reported, never silently used.
OVERRIDE_KEYS = ("in_delta", "out_delta", "dur_delta", "crop", "transition", "text", "gain_db",
                 "volume_db", "mute")
_APPLIES = {
    "shot_clip": {"in_delta", "out_delta", "dur_delta", "crop", "transition", "volume_db", "mute"},
    "shot_hold": {"in_delta", "dur_delta", "crop", "transition"},
    "shot_still": {"dur_delta", "crop", "transition"},
    "card": {"dur_delta", "transition"},
    "layer_clip": {"in_delta", "out_delta", "crop", "volume_db", "mute"},
    "layer_hold": {"in_delta", "crop"},
    "layer_still": {"crop"},
    "text_over": {"text"},
    "text_at": {"text", "dur_delta"},
    "audio": {"in_delta", "out_delta", "gain_db"},
}
_KIND_NAMES = {
    "shot_clip": "a shot of a clip", "shot_hold": "a held frame", "shot_still": "a shot of a still",
    "card": "a card", "layer_clip": "a layer of a clip", "layer_hold": "a layer holding a frame",
    "layer_still": "a layer of a still", "text_over": "text shown over items",
    "text_at": "text placed with at/dur", "audio": "an audio item",
}

FULL = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}

# Set by the worker to the program's file name, so a reported line is always a program line.
PROGRAM_FILENAME = "video.py"


class ProgramError(Exception):
    """A mistake in the program, reported to its author with the program line."""

    def __init__(self, message, line=None):
        super().__init__(message)
        self.line = line if line is not None else _caller_line()


def _caller_line():
    """The line of the outermost program frame on the stack.

    The build function is the outermost program frame while it runs, so this is the line in
    the build function that made the call, even when the call went through a helper the program
    defines.
    """
    f = sys._getframe(1)
    line = None
    while f is not None:
        if f.f_code.co_filename == PROGRAM_FILENAME:
            line = f.f_lineno
        f = f.f_back
    return line


def _r(v, n=4):
    v = round(float(v), n)
    return 0.0 if v == 0 else v


def _num(value, what, *, minimum=None, maximum=None, allow_none=False):
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProgramError(f"{what} must be a number, got {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise ProgramError(f"{what} must be a finite number, got {value!r}")
    if minimum is not None and value < minimum:
        raise ProgramError(f"{what} must be at least {minimum:g}, got {value:g}")
    if maximum is not None and value > maximum:
        raise ProgramError(f"{what} must be at most {maximum:g}, got {value:g}")
    return value


def _color(value, what):
    if not isinstance(value, str):
        raise ProgramError(f"{what} must be a color like \"#1A2B3C\", got {value!r}")
    s = value.strip()
    hexdigits = "0123456789abcdefABCDEF"
    if s.startswith("#") and len(s) == 4 and all(c in hexdigits for c in s[1:]):
        s = "#" + "".join(c * 2 for c in s[1:])
    if not (s.startswith("#") and len(s) == 7 and all(c in hexdigits for c in s[1:])):
        raise ProgramError(f"{what} must be a color like \"#1A2B3C\", got {value!r}")
    return s.upper()


def _rect(value, what):
    if not isinstance(value, dict) or any(k not in value for k in ("x", "y", "w", "h")):
        raise ProgramError(f"{what} must be a dict with x, y, w and h, got {value!r}")
    return {k: _num(value[k], f"{what}['{k}']") for k in ("x", "y", "w", "h")}


def _crop(value, what):
    if value is None:
        return dict(FULL)
    r = _rect(value, what)
    eps = 1e-6
    if r["w"] <= 0 or r["h"] <= 0:
        raise ProgramError(f"{what} needs a positive w and h (fractions of the source frame), got {value!r}")
    if r["x"] < -eps or r["y"] < -eps or r["x"] + r["w"] > 1 + eps or r["y"] + r["h"] > 1 + eps:
        raise ProgramError(
            f"{what} is in fractions of the source frame and must lie inside 0..1 "
            f"(x + w <= 1, y + h <= 1), got {value!r}")
    return _clamp_rect(r)


def _clamp_rect(r):
    """Keep a crop inside the source frame with a sane minimum size."""
    x = min(max(float(r["x"]), 0.0), 0.99)
    y = min(max(float(r["y"]), 0.0), 0.99)
    w = min(max(float(r["w"]), 0.01), 1.0 - x)
    h = min(max(float(r["h"]), 0.01), 1.0 - y)
    return {"x": _r(x, 5), "y": _r(y, 5), "w": _r(w, 5), "h": _r(h, 5)}


def _box(value, what):
    r = _rect(value, what)
    if r["w"] <= 0 or r["h"] <= 0:
        raise ProgramError(f"{what} needs a positive w and h in output pixels, got {value!r}")
    return {k: _r(r[k], 2) for k in ("x", "y", "w", "h")}


def _transition(value, what):
    if value is None:
        return {"kind": "cut", "duration": 0.0}
    if isinstance(value, dict):
        kind, dur, color = value.get("kind"), value.get("duration", 0.0), value.get("color")
    elif isinstance(value, (tuple, list)) and 1 <= len(value) <= 3:
        kind = value[0]
        dur = value[1] if len(value) > 1 else 0.0
        color = value[2] if len(value) > 2 else None
    elif isinstance(value, str):
        kind, dur, color = value, 0.0, None
    else:
        raise ProgramError(
            f"{what} must be (\"cut\", 0), (\"dissolve\", seconds), (\"wipe\", seconds) or "
            f"(\"dip\", seconds, \"#color\"), got {value!r}")
    if kind not in TRANSITION_KINDS:
        raise ProgramError(f"{what} kind {kind!r} is unknown; use one of: {', '.join(TRANSITION_KINDS)}")
    dur = 0.0 if kind == "cut" else _num(dur, f"{what} length", minimum=0.0, maximum=10.0)
    tr = {"kind": kind, "duration": _r(dur)}
    if kind == "dip":
        tr["color"] = _color(color if color is not None else "#000000", f"{what} color")
    elif color is not None:
        raise ProgramError(f"{what}: only a dip takes a color")
    return tr


class Take:
    """Facts about one take of a slot."""

    def __init__(self, slot, kind, data):
        self.slot = slot
        self.kind = kind
        self.id = data["id"]
        self.label = data.get("label") or self.id
        self.duration = None if kind == "still" else _maybe_float(data.get("duration"))
        self.width = int(data.get("width") or 0) or None
        self.height = int(data.get("height") or 0) or None
        self.fps = _maybe_float(data.get("fps"))
        self.has_audio = bool(data.get("has_audio")) if kind != "still" else False
        self.marks = dict(data.get("marks") or {})
        self.media_id = data.get("media_id")
        self.media_hash = data.get("media_hash")

    def mark(self, name):
        if name not in self.marks:
            have = ", ".join(sorted(self.marks)) or "none"
            raise ProgramError(f"take '{self.id}' of slot '{self.slot}' has no mark '{name}' (it has: {have})")
        return float(self.marks[name])

    def __repr__(self):
        return f"Take(slot={self.slot!r}, id={self.id!r}, kind={self.kind!r}, duration={self.duration!r})"


def _maybe_float(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class Item:
    """What a declaration returns: where the item sits on the timeline."""

    def __init__(self, d):
        self._d = d

    id = property(lambda s: s._d["id"])
    start = property(lambda s: s._d["start"])
    duration = property(lambda s: s._d["duration"])
    end = property(lambda s: _r(s._d["start"] + s._d["duration"]))
    track = property(lambda s: s._d["track"])

    def __repr__(self):
        return f"Item({self.id!r}, start={self.start}, duration={self.duration})"


class Production:
    def __init__(self, meta, slots, edits, fonts=None):
        self.width = int(meta["width"])
        self.height = int(meta["height"])
        self.fps = meta["fps"]
        self.background = meta["background"]
        self._slots = slots or {}
        edits = edits or {}
        self._overrides = dict(edits.get("overrides") or {})
        self._take_edits = dict(edits.get("takes") or {})
        self._values = dict(edits.get("params") or {})
        self._fonts = list(fonts) if fonts else None
        self._params = []
        self._param_names = {}
        self._items = {t: [] for t in TRACK_ORDER}
        self._ids = {}
        self._slots_used = {}
        self._warnings = []
        self._cursor = 0.0
        self._last_main = None

    # ---- parameters -------------------------------------------------------------------

    def _param(self, spec, coerce):
        name = spec["name"]
        if not isinstance(name, str) or not name:
            raise ProgramError(f"a knob needs a name (a non-empty string), got {name!r}")
        if name in self._param_names:
            raise ProgramError(f"two knobs are both named '{name}' (the first is at line {self._param_names[name]})")
        line = _caller_line()
        self._param_names[name] = line
        spec["default"] = coerce(spec["default"], True)
        value = spec["default"]
        if name in self._values:
            try:
                value = coerce(self._values[name], False)
            except ProgramError as e:
                self._warnings.append(f"knob '{name}': the edited value was set aside ({e})")
        spec["value"] = value
        spec["label"] = spec.get("label") or name
        spec["line"] = line
        self._params.append(spec)
        return value

    def number(self, name, default, *, min, max, step=0.05, label=None):
        lo = _num(min, f"knob '{name}' min")
        hi = _num(max, f"knob '{name}' max")
        if hi < lo:
            raise ProgramError(f"knob '{name}' has max {hi:g} below min {lo:g}")
        st = _num(step, f"knob '{name}' step", minimum=0.0)

        def coerce(v, is_default):
            v = _num(v, f"knob '{name}' {'default' if is_default else 'value'}")
            if is_default and not lo <= v <= hi:
                raise ProgramError(f"knob '{name}' default {v:g} is outside min {lo:g} and max {hi:g}")
            return float(_bmin(_bmax(v, lo), hi))

        return self._param({"name": name, "kind": "number", "default": default, "min": lo, "max": hi,
                            "step": st, "label": label}, coerce)

    def toggle(self, name, default, *, label=None):
        def coerce(v, is_default):
            if not isinstance(v, bool):
                raise ProgramError(f"knob '{name}' {'default' if is_default else 'value'} must be True or False, got {v!r}")
            return v

        return self._param({"name": name, "kind": "toggle", "default": default, "label": label}, coerce)

    def _options(self, name, options):
        try:
            opts = [{"value": v, "label": str(lbl)} for v, lbl in options]
        except (TypeError, ValueError):
            raise ProgramError(f"knob '{name}' options must be a list of (value, label) pairs, got {options!r}") from None
        if not opts:
            raise ProgramError(f"knob '{name}' needs at least one option")
        for o in opts:
            if not isinstance(o["value"], (str, int, float, bool)) and o["value"] is not None:
                raise ProgramError(f"knob '{name}' option values must be strings or numbers, got {o['value']!r}")
        return opts

    def choice(self, name, default, *, options, label=None):
        opts = self._options(name, options)
        allowed = [o["value"] for o in opts]

        def coerce(v, is_default):
            if v not in allowed:
                raise ProgramError(f"knob '{name}' {'default' if is_default else 'value'} {v!r} is not one of the options: "
                                   f"{', '.join(repr(a) for a in allowed)}")
            return v

        return self._param({"name": name, "kind": "choice", "default": default, "options": opts,
                            "label": label}, coerce)

    def subset(self, name, default, *, options, label=None):
        """An ordered choice of several options. `options` is a list of (value, label)."""
        opts = self._options(name, options)
        allowed = [o["value"] for o in opts]

        def coerce(v, is_default):
            if not isinstance(v, (list, tuple)):
                raise ProgramError(f"knob '{name}' {'default' if is_default else 'value'} must be a list, got {v!r}")
            bad = [x for x in v if x not in allowed]
            if bad:
                raise ProgramError(f"knob '{name}' has values that are not options: {', '.join(repr(b) for b in bad)} "
                                   f"(options: {', '.join(repr(a) for a in allowed)})")
            out = []
            for x in v:
                if x not in out:
                    out.append(x)
            return out

        return list(self._param({"name": name, "kind": "subset", "default": default, "options": opts,
                                 "label": label}, coerce))

    # ---- media facts ------------------------------------------------------------------

    def take(self, slot):
        """The chosen take of a slot."""
        if not isinstance(slot, str) or slot not in self._slots:
            have = ", ".join(sorted(self._slots)) or "none"
            raise ProgramError(f"there is no slot named {slot!r} (slots: {have})")
        s = self._slots[slot]
        takes = s.get("takes") or []
        if not takes:
            raise ProgramError(f"slot '{slot}' has no takes yet")
        data = takes[0]
        want = self._take_edits.get(slot)
        if want is not None:
            found = next((t for t in takes if t.get("id") == want), None)
            if found is None:
                if slot not in self._slots_used:
                    self._warnings.append(f"slot '{slot}': the chosen take '{want}' no longer exists, "
                                          f"so its first take '{data['id']}' is used")
            else:
                data = found
        self._slots_used.setdefault(slot, data["id"])
        return Take(slot, s.get("kind") or "clip", data)

    def _area(self, area):
        if area is None:
            return {"x": 0.0, "y": 0.0, "w": float(self.width), "h": float(self.height)}
        return _box(area, "area")

    def _cropped_size(self, crop, take, what):
        if not isinstance(take, Take):
            raise ProgramError(f"{what} needs a take from p.take(slot), got {take!r}")
        if take.kind == "audio" or not take.width or not take.height:
            raise ProgramError(f"{what}: take '{take.id}' of slot '{take.slot}' has no picture size")
        crop = _crop(crop, "crop")
        return crop["w"] * take.width, crop["h"] * take.height

    def fit(self, crop, take, area=None, max_scale=None):
        """The box where the cropped picture lands fitted inside `area` (output pixels), centered."""
        cw, ch = self._cropped_size(crop, take, "p.fit")
        a = self._area(area)
        s = _bmin(a["w"] / cw, a["h"] / ch)
        if max_scale is not None:
            s = _bmin(s, _num(max_scale, "max_scale", minimum=0.0001))
        w, h = cw * s, ch * s
        return {"x": _r(a["x"] + (a["w"] - w) / 2, 2), "y": _r(a["y"] + (a["h"] - h) / 2, 2),
                "w": _r(w, 2), "h": _r(h, 2)}

    def fill(self, crop, take, area=None):
        """The box where the cropped picture covers `area` (output pixels), centered."""
        cw, ch = self._cropped_size(crop, take, "p.fill")
        a = self._area(area)
        s = _bmax(a["w"] / cw, a["h"] / ch)
        w, h = cw * s, ch * s
        return {"x": _r(a["x"] + (a["w"] - w) / 2, 2), "y": _r(a["y"] + (a["h"] - h) / 2, 2),
                "w": _r(w, 2), "h": _r(h, 2)}

    @property
    def now(self):
        """Where the main track currently ends."""
        return _r(self._cursor)

    @property
    def last(self):
        """The last main-track item, or None before the first."""
        return self._last_main

    # ---- items ------------------------------------------------------------------------

    def _claim(self, id, line):
        if not isinstance(id, str) or not id.strip():
            raise ProgramError(f"an item id must be a non-empty string, got {id!r}")
        if id in self._ids:
            raise ProgramError(f"two items are both named '{id}' (the first is at line {self._ids[id]}); "
                               f"every item needs its own id")
        self._ids[id] = line
        ov = self._overrides.get(id) or {}
        return dict(ov) if isinstance(ov, dict) else {}

    def _check_keys(self, id, ov, kind):
        extra = sorted(k for k in ov if k not in _APPLIES[kind])
        if extra:
            self._warnings.append(f"'{id}' is {_KIND_NAMES[kind]}, so these hand edits do not apply to it: "
                                  f"{', '.join(extra)}")

    def _picture(self, id, slot, line, ov, *, src, dur, hold, crop, box, fit, role):
        """Resolve a picture item: what the program asked for, then the hand edits for this id."""
        take = self.take(slot)
        if take.kind == "audio":
            raise ProgramError(f"'{id}' uses slot '{slot}', which holds sound; use p.audio for it")
        if fit not in FIT_MODES:
            raise ProgramError(f"'{id}': fit must be \"fill\" or \"fit\", got {fit!r}")
        edited = []
        is_still = take.kind == "still"
        hold = bool(hold) or is_still
        frame = 1.0 / (take.fps or self.fps)
        if is_still:
            src_in = src_out = 0.0
            if dur is None:
                raise ProgramError(f"'{id}' shows a still, so it needs dur= (seconds on screen)")
        else:
            if take.duration is None or take.duration <= 0:
                raise ProgramError(f"take '{take.id}' of slot '{slot}' has no known length")
            if src is None:
                src_in, src_out = 0.0, take.duration
            else:
                if not isinstance(src, (tuple, list)) or len(src) != 2:
                    raise ProgramError(f"'{id}': src must be (start, end) in seconds of the take, got {src!r}")
                src_in = _num(src[0], f"'{id}' src start")
                src_out = _num(src[1], f"'{id}' src end")
                if src_in >= take.duration:
                    raise ProgramError(f"'{id}': src starts at {src_in:g}s but take '{take.id}' of slot '{slot}' "
                                       f"is only {take.duration:g}s long")
                src_in = _bmax(0.0, src_in)
                src_out = _bmin(take.duration, src_out)
            if hold:
                src_out = src_in
                if dur is None:
                    raise ProgramError(f"'{id}' holds a frame, so it needs dur= (seconds on screen)")
            elif src_out - src_in < frame - 1e-6:
                raise ProgramError(f"'{id}' uses {_bmax(0.0, src_out - src_in):.3f}s of take '{take.id}', "
                                   f"less than one frame; widen src")
        if dur is not None:
            dur = _num(dur, f"'{id}' dur")
            if dur < 1.0 / self.fps - 1e-6:
                raise ProgramError(f"'{id}': dur={dur:g} is shorter than one frame ({1.0 / self.fps:.4f}s)")
        crop = _crop(crop, f"'{id}' crop")
        kind = "still" if is_still else "clip"
        role_kind = f"{role}_{'still' if is_still else ('hold' if hold else 'clip')}"
        if hold:
            speed = 0.0
            duration = dur if dur is not None else 0.0
        else:
            duration = dur if dur is not None else src_out - src_in
            speed = (src_out - src_in) / duration if duration > 0 else 1.0
        base = {"src_in": _r(src_in), "src_out": _r(src_out), "duration": _r(duration), "crop": dict(crop)}

        # Hand edits. Trims are offsets from what the program asked for, so they keep meaning
        # the same thing after the program or the take changes.
        if not is_still and ("in_delta" in ov or "out_delta" in ov) and "in_delta" in _APPLIES[role_kind]:
            di = _ov_num(ov, "in_delta")
            do = _ov_num(ov, "out_delta") if "out_delta" in _APPLIES[role_kind] else 0.0
            if hold:
                if di:
                    src_in = src_out = _bmin(_bmax(src_in + di, 0.0),
                                                      _bmax(0.0, take.duration - frame))
                    edited.append("in_delta")
            elif di or do:
                a = _bmin(_bmax(src_in + di, 0.0), take.duration - frame)
                b = _bmin(_bmax(src_out + do, a + frame), take.duration)
                if role == "shot":
                    duration = duration + ((b - a) - (src_out - src_in)) / speed
                src_in, src_out = a, b
                if di:
                    edited.append("in_delta")
                if do:
                    edited.append("out_delta")
        if "dur_delta" in ov and "dur_delta" in _APPLIES[role_kind]:
            dd = _ov_num(ov, "dur_delta")
            if dd:
                duration = _bmax(1.0 / self.fps, duration + dd)
                edited.append("dur_delta")
        if not hold and duration > 0:
            speed = (src_out - src_in) / duration
        c = ov.get("crop")
        if isinstance(c, dict) and isinstance(c.get("rect"), dict):
            if c.get("take") == take.id:
                try:
                    crop = _clamp_rect(_rect(c["rect"], "crop"))
                    edited.append("crop")
                except ProgramError:
                    self._warnings.append(f"'{id}': the hand-drawn crop is not a valid rect and was set aside")
            else:
                self._warnings.append(f"'{id}': the hand-drawn crop was drawn on take '{c.get('take')}', so it is "
                                      f"set aside while take '{take.id}' is chosen")

        if box is None:
            frame_area = {"x": 0, "y": 0, "w": self.width, "h": self.height}
            box = self.fill(crop, take, frame_area) if fit == "fill" else self.fit(crop, take, frame_area)
        else:
            box = _box(box, f"'{id}' box")
        return {
            "id": id, "kind": kind, "slot": slot, "take": take.id,
            "media_id": take.media_id, "media_hash": take.media_hash,
            "src_in": _r(src_in), "src_out": _r(src_out), "speed": _r(speed, 5), "hold": hold,
            "duration": _r(duration), "crop": crop, "box": box, "opacity": 1.0,
            "media_duration": take.duration, "has_audio": take.has_audio,
            "edited": edited, "base": base, "line": line, "ov": ov, "_role": role_kind,
        }

    def _sound(self, d, ov, volume_db, mute, role_kind):
        volume_db = _num(volume_db, f"'{d['id']}' volume_db", minimum=-120.0, maximum=24.0)
        if not isinstance(mute, bool):
            raise ProgramError(f"'{d['id']}': mute must be True or False, got {mute!r}")
        d["base"]["volume_db"] = _r(volume_db, 2)
        d["base"]["mute"] = mute
        if "volume_db" in ov and "volume_db" in _APPLIES[role_kind]:
            volume_db = _bmin(_bmax(_ov_num(ov, "volume_db"), -120.0), 24.0)
            d["edited"].append("volume_db")
        if "mute" in ov and "mute" in _APPLIES[role_kind] and isinstance(ov["mute"], bool):
            mute = ov["mute"]
            d["edited"].append("mute")
        d["volume_db"] = _r(volume_db, 2)
        d["mute"] = mute

    def _place_main(self, d, transition, ov, label):
        """Put a resolved item on the main track after the previous one."""
        tr = _transition(transition, f"'{d['id']}' transition")
        d["base"]["transition"] = dict(tr)
        if "transition" in ov and "transition" in _APPLIES[d["_role"]]:
            try:
                tr = _transition(ov["transition"], "transition")
                d["edited"].append("transition")
            except ProgramError as e:
                self._warnings.append(f"'{d['id']}': the hand-edited transition was set aside ({e})")
        prev = self._last_main
        if prev is None:
            tr = {"kind": "cut", "duration": 0.0}
        asked = tr["duration"]
        if tr["kind"] in ("dissolve", "wipe", "dip"):
            # Never overlap a third shot: what the previous shot already spends on its own way
            # in is not available to this transition.
            pd = prev._d
            spare = pd["duration"] - pd["transition"]["duration"] if pd["transition"]["kind"] in ("dissolve", "wipe") else pd["duration"]
            limit = 0.8 * spare
            if tr["kind"] != "dip":
                limit = _bmin(limit, 0.8 * d["duration"])
            tr["duration"] = _r(_bmax(0.0, _bmin(asked, limit)))
            if tr["duration"] < asked - 1e-4:
                self._warnings.append(f"the {tr['kind']} into '{d['id']}' was shortened from {asked:g}s to "
                                      f"{tr['duration']:g}s to fit the shots around it")
            if tr["duration"] <= 0:
                tr = {"kind": "cut", "duration": 0.0}
        if tr["kind"] in ("dissolve", "wipe"):
            d["start"] = _r(self._cursor - tr["duration"])
        else:
            d["start"] = _r(self._cursor)
            if tr["kind"] == "dip":
                prev._d["out"] = {"kind": "dip", "duration": tr["duration"], "color": tr["color"]}
        d["transition"] = tr
        d["out"] = None
        d["track"] = "V1"
        d["label"] = label or _id_label(d["id"])
        self._items["V1"].append(d)
        self._cursor = d["start"] + d["duration"]
        self._last_main = Item(d)
        return self._last_main

    def shot(self, id, slot, *, src=None, dur=None, hold=False, crop=None, box=None, fit="fill",
             transition=None, volume_db=0.0, mute=False, label=None):
        """The next item on the main track. It starts where the previous one ends."""
        line = _caller_line()
        ov = self._claim(id, line)
        d = self._picture(id, slot, line, ov, src=src, dur=dur, hold=hold, crop=crop, box=box, fit=fit,
                          role="shot")
        self._check_keys(id, ov, d["_role"])
        self._sound(d, ov, volume_db, mute, d["_role"])
        return self._place_main(d, transition, ov, label)

    def card(self, id, *, dur, color="#000000", transition=None, label=None):
        """A main-track item that is a solid color."""
        line = _caller_line()
        ov = self._claim(id, line)
        self._check_keys(id, ov, "card")
        dur = _num(dur, f"'{id}' dur")
        if dur < 1.0 / self.fps - 1e-6:
            raise ProgramError(f"'{id}': dur={dur:g} is shorter than one frame ({1.0 / self.fps:.4f}s)")
        color = _color(color, f"'{id}' color")
        edited = []
        base = {"duration": _r(dur)}
        if "dur_delta" in ov:
            dd = _ov_num(ov, "dur_delta")
            if dd:
                dur = _bmax(1.0 / self.fps, dur + dd)
                edited.append("dur_delta")
        d = {"id": id, "kind": "card", "color": color, "duration": _r(dur), "opacity": 1.0,
             "edited": edited, "base": base, "line": line, "ov": ov, "_role": "card"}
        return self._place_main(d, transition, ov, label)

    def layer(self, id, slot, *, over, src=None, hold=False, crop=None, box=None, fit="fit", opacity=1.0,
              label=None):
        """A second picture above the main track for exactly as long as `over` runs."""
        line = _caller_line()
        ov = self._claim(id, line)
        items = _items_of(over, f"'{id}' over")
        start = _bmin(i.start for i in items)
        end = _bmax(i.end for i in items)
        span = end - start
        if span < 1.0 / self.fps - 1e-6:
            raise ProgramError(f"'{id}' would be shown for less than a frame")
        d = self._picture(id, slot, line, ov, src=src, dur=span, hold=hold, crop=crop, box=box, fit=fit,
                          role="layer")
        self._check_keys(id, ov, d["_role"])
        opacity = _num(opacity, f"'{id}' opacity", minimum=0.0, maximum=1.0)
        d["opacity"] = _r(opacity, 4)
        d["start"], d["duration"] = _r(start), _r(span)
        d["base"]["duration"] = _r(span)
        if not d["hold"]:
            d["speed"] = _r((d["src_out"] - d["src_in"]) / span, 5)
        # A layer is silent unless a hand edit turns its sound on.
        self._sound(d, ov, 0.0, True, d["_role"])
        first = _bmin(items, key=lambda i: i.start)
        d["follows"] = first.id
        d["over"] = [i.id for i in items]
        d["track"] = "V2"
        d["label"] = label or _id_label(id)
        self._items["V2"].append(d)
        return Item(d)

    def text(self, id, text, *, over=None, at=None, dur=None, style="caption", size=None, color="#FFFFFF",
             align="center", position=None, font=None, label=None):
        """Text above everything, across `over` (an item or a list of items) or at `at` for `dur`."""
        line = _caller_line()
        ov = self._claim(id, line)
        if not isinstance(text, str):
            raise ProgramError(f"'{id}': text must be a string, got {text!r}")
        if style not in TEXT_STYLES:
            raise ProgramError(f"'{id}': style {style!r} is unknown; use one of: {', '.join(TEXT_STYLES)}")
        if align not in TEXT_ALIGNS:
            raise ProgramError(f"'{id}': align {align!r} is unknown; use one of: {', '.join(TEXT_ALIGNS)}")
        color = _color(color, f"'{id}' color")
        if size is None:
            size = _bmax(8, int(round(STYLE_SIZES[style] * self.height)))
        else:
            size = int(round(_num(size, f"'{id}' size", minimum=4, maximum=self.height)))
        if position is not None:
            if not isinstance(position, (tuple, list)) or len(position) != 2:
                raise ProgramError(f"'{id}': position must be (x, y) fractions of the frame, got {position!r}")
            position = [_r(_num(position[0], f"'{id}' position x"), 4), _r(_num(position[1], f"'{id}' position y"), 4)]
        if font is None:
            font = DEFAULT_FONT
        elif self._fonts is not None and font not in self._fonts:
            raise ProgramError(f"'{id}': there is no font {font!r}; fonts: {', '.join(self._fonts)}")
        edited = []
        if over is not None:
            if at is not None or dur is not None:
                raise ProgramError(f"'{id}': give either over= or at= with dur=, not both")
            items = _items_of(over, f"'{id}' over")
            start = _bmin(i.start for i in items)
            end = _bmax(i.end for i in items)
            over_ids = [i.id for i in items]
            role = "text_over"
            base = {"text": text}
        else:
            if at is None or dur is None:
                raise ProgramError(f"'{id}' needs over= (an item or list of items) or both at= and dur=")
            start = _num(at, f"'{id}' at", minimum=0.0)
            d0 = _num(dur, f"'{id}' dur", minimum=0.0)
            end = start + d0
            over_ids = []
            role = "text_at"
            base = {"text": text, "duration": _r(d0)}
            if "dur_delta" in ov:
                dd = _ov_num(ov, "dur_delta")
                if dd:
                    end = start + _bmax(1.0 / self.fps, d0 + dd)
                    edited.append("dur_delta")
        self._check_keys(id, ov, role)
        if "text" in ov:
            if isinstance(ov["text"], str):
                text = ov["text"]
                edited.append("text")
            else:
                self._warnings.append(f"'{id}': the hand-edited text is not a string and was set aside")
        if end - start < 1.0 / self.fps - 1e-6:
            self._warnings.append(f"'{id}' is shown for less than a frame")
        d = {"id": id, "label": label or _words_label(text), "kind": "text", "track": "text", "text": text, "style": style,
             "size": size, "color": color, "align": align, "position": position, "font": font,
             "start": _r(start), "duration": _r(_bmax(0.0, end - start)), "over": over_ids,
             "edited": edited, "base": base, "line": line, "ov": ov}
        self._items["text"].append(d)
        return Item(d)

    def audio(self, id, slot, *, at, src=None, gain_db=0.0, fade_in=0.0, fade_out=0.0, envelope=(), label=None):
        """A stretch of sound placed at `at` on the timeline.

        `envelope` is a list of (time on the timeline, change in dB) points, linear between them.
        """
        line = _caller_line()
        ov = self._claim(id, line)
        self._check_keys(id, ov, "audio")
        take = self.take(slot)
        if take.kind == "still" or (take.kind == "clip" and not take.has_audio):
            raise ProgramError(f"'{id}': take '{take.id}' of slot '{slot}' has no sound")
        if take.duration is None or take.duration <= 0:
            raise ProgramError(f"take '{take.id}' of slot '{slot}' has no known length")
        at = _num(at, f"'{id}' at", minimum=0.0)
        if src is None:
            a, b = 0.0, take.duration
        else:
            if not isinstance(src, (tuple, list)) or len(src) != 2:
                raise ProgramError(f"'{id}': src must be (start, end) in seconds of the take, got {src!r}")
            a = _bmax(0.0, _num(src[0], f"'{id}' src start"))
            b = _bmin(take.duration, _num(src[1], f"'{id}' src end"))
        gain_db = _num(gain_db, f"'{id}' gain_db", minimum=-120.0, maximum=24.0)
        fade_in = _num(fade_in, f"'{id}' fade_in", minimum=0.0)
        fade_out = _num(fade_out, f"'{id}' fade_out", minimum=0.0)
        env = []
        try:
            pts = list(envelope or ())
        except TypeError:
            raise ProgramError(f"'{id}': envelope must be a list of (time, dB) pairs, got {envelope!r}") from None
        for pt in pts:
            if not isinstance(pt, (tuple, list)) or len(pt) != 2:
                raise ProgramError(f"'{id}': each envelope point must be (time on the timeline, change in dB), got {pt!r}")
            env.append({"t": _r(_num(pt[0], f"'{id}' envelope time")), "db": _r(_num(pt[1], f"'{id}' envelope dB"), 2)})
        env.sort(key=lambda e: e["t"])
        base = {"src_in": _r(a), "src_out": _r(b), "gain_db": _r(gain_db, 2), "duration": _r(_bmax(0.0, b - a))}
        edited = []
        di = _ov_num(ov, "in_delta") if "in_delta" in ov else 0.0
        do = _ov_num(ov, "out_delta") if "out_delta" in ov else 0.0
        if di or do:
            na = _bmin(_bmax(a + di, 0.0), take.duration)
            nb = _bmin(_bmax(b + do, na), take.duration)
            # Trimming the head keeps the sound in place on the timeline: it starts later.
            at = _bmax(0.0, at + (na - a))
            a, b = na, nb
            if di:
                edited.append("in_delta")
            if do:
                edited.append("out_delta")
        if "gain_db" in ov:
            gain_db = _bmin(_bmax(_ov_num(ov, "gain_db"), -120.0), 24.0)
            edited.append("gain_db")
        length = _bmax(0.0, b - a)
        if length < 0.01:
            self._warnings.append(f"'{id}' has no sound left in its window and is silent")
        d = {"id": id, "label": label or _id_label(id), "kind": "audio", "track": "audio", "slot": slot, "take": take.id,
             "media_id": take.media_id, "media_hash": take.media_hash,
             "start": _r(at), "duration": _r(length), "src_in": _r(a), "src_out": _r(b),
             "gain_db": _r(gain_db, 2), "fade_in": _r(_bmin(fade_in, length)),
             "fade_out": _r(_bmin(fade_out, length)), "envelope": env,
             "media_duration": take.duration, "edited": edited, "base": base, "line": line, "ov": ov}
        self._items["audio"].append(d)
        return Item(d)

    # ---- result -----------------------------------------------------------------------

    def document(self):
        ends = [i["start"] + i["duration"] for t in ("V1", "V2", "text") for i in self._items[t]]
        duration = _r(_bmax([self._cursor] + ends))
        for a in self._items["audio"]:
            if a["start"] + a["duration"] > duration + 1e-3:
                self._warnings.append(f"'{a['id']}' runs past the end of the video ({duration:g}s) and is cut there")
        if duration <= 0:
            self._warnings.append("the program declared nothing to show, so the video is empty")
        for t in self._items.values():
            for it in t:
                it.pop("_role", None)
                it.setdefault("label", it["id"])
        slots = {}
        for name, s in self._slots.items():
            takes = s.get("takes") or []
            chosen = self._slots_used.get(name)
            if chosen is None and takes:
                want = self._take_edits.get(name)
                chosen = want if any(t.get("id") == want for t in takes) else takes[0].get("id")
            slots[name] = {"kind": s.get("kind") or "clip", "chosen": chosen, "used": name in self._slots_used,
                           "takes": [{k: t.get(k) for k in ("id", "media_id", "media_hash", "label", "duration",
                                                            "width", "height", "fps", "has_audio", "marks")}
                                     for t in takes]}
        for name in self._take_edits:
            if name not in self._slots:
                self._warnings.append(f"a take was chosen for slot '{name}', which no longer exists")
        for name in self._values:
            if name not in self._param_names:
                self._warnings.append(f"knob '{name}' has an edited value but the program no longer has that knob")
        orphans = [{"id": i, "keys": sorted(o)} for i, o in self._overrides.items()
                   if i not in self._ids and isinstance(o, dict) and o]
        return {
            "width": self.width, "height": self.height, "fps": self.fps, "background": self.background,
            "duration": duration,
            "params": self._params,
            "tracks": [{"id": t, "kind": "video" if t in VIDEO_TRACKS else t, "items": self._items[t]}
                       for t in TRACK_ORDER],
            "slots": slots,
            "orphans": orphans,
            "warnings": self._warnings,
        }


def _ov_num(ov, key):
    v = ov.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return 0.0
    return float(v)


def _items_of(over, what):
    items = list(over) if isinstance(over, (list, tuple)) else [over]
    if not items:
        raise ProgramError(f"{what} needs at least one item")
    for i in items:
        if not isinstance(i, Item):
            raise ProgramError(f"{what} must be an item (what p.shot, p.card, p.layer or p.text returned) or a "
                               f"list of them, got {i!r}")
    return items


# The program may shadow min/max with knob names; the library never does.
_bmin = min
_bmax = max


def production(width=1280, height=720, fps=24, background="#000000"):
    """Mark the function that builds the timeline. It receives the production as `p`."""
    w = int(_num(width, "production width", minimum=16, maximum=7680))
    h = int(_num(height, "production height", minimum=16, maximum=4320))
    if w % 2 or h % 2:
        raise ProgramError(f"production width and height must be even numbers, got {w}x{h}")
    f = _num(fps, "production fps", minimum=1, maximum=120)
    if f == int(f):
        f = int(f)
    meta = {"width": w, "height": h, "fps": f, "background": _color(background, "production background")}

    def wrap(fn):
        if not callable(fn):
            raise ProgramError("@production(...) must decorate the build function: def build(p): ...")
        fn.__production__ = meta
        return fn

    return wrap


def build_timeline(fn, slots, edits, fonts=None):
    """Run a decorated build function and return the timeline document."""
    p = Production(fn.__production__, slots, edits, fonts)
    fn(p)
    return p.document()
