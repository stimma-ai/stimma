"""The library a production program is written against.

A production program renders nothing. It declares items and this library lays them out, so
running it yields a timeline document: tracks of items with stable ids, start times, source
windows, crops, boxes and transitions. The player and the renderer read only that document.

Two things feed a run besides the program's own text:

* Media facts. ``p.take(slot)`` returns the chosen take of a slot: its length, size, frame rate
  and named marks. The program computes from these, so choosing another take reshapes whatever
  depends on it.
* Hand edits. An edit is stored by item id and applied here, at the moment the item is
  declared, so everything the program computes afterwards already sees the edited value. The
  two edits that change the main track as a whole, removing a shot and the order of the shots,
  are applied once the program has run: the main track is laid out again and what is tied to
  its items moves with them.
* Things added by hand: a shot, the later piece of a shot that was split, words over a shot, captions of a voice, or a
  sound. Each is declared after the program has run, under an id of its own, through the same calls
  the program uses, so every other hand edit works on it too.

Every start and length lands on the timeline's frame grid.

This module is self-contained on purpose: the worker imports only it (and ``math``) on every
run, so it must stay light. Nothing here touches files, the network or the app.
"""

import math
import sys

try:
    from productions import elements as _elements
    from productions import looks as _looks
    from productions import motion as _motion
    from productions import templates as _templates
except ImportError:  # the worker imports this file as a top-level module
    import elements as _elements
    import looks as _looks
    import motion as _motion
    import templates as _templates

VIDEO_TRACKS = ("V2", "V1")
TRACK_ORDER = ("text", "V2", "V1", "audio")
TRANSITION_KINDS = ("cut", "dissolve", "wipe", "dip")
TEXT_STYLES = ("title", "caption", "label")
TEXT_ALIGNS = ("left", "center", "right")
# The looks words had before rules 6 (looks.OLD_LOOKS maps them onto today's).
TEXT_LOOKS = ("shadow", "box", "outline")
FIT_MODES = ("fill", "fit")
# Text size in output pixels for each style, as a fraction of the frame height.
def _id_label(id):
    """A readable default name for an item: "street-food_stall" reads "Street food stall"."""
    words = str(id).replace("-", " ").replace("_", " ").strip()
    return (words[:1].upper() + words[1:]) if words else str(id)


def _names_nothing(id):
    """Whether an id says nothing about its shot: "clip", "shot-3", "clip-1f0ab"."""
    head, *rest = str(id).split("-")
    return head in ("shot", "clip") and len(rest) <= 3 and all(part.isalnum() and len(part) <= 5 for part in rest)


def _words_label(text):
    first = str(text).strip().splitlines()[0] if str(text).strip() else ""
    return first if len(first) <= 40 else first[:39].rstrip() + "\u2026"


STYLE_SIZES = {"title": 0.085, "caption": 0.052, "label": 0.036}
# The font file videos saved before rules 6 set their words in when the program named none.
OLD_DEFAULT_FONT = "LiberationSans-Bold"
# Override keys each item kind honors. Anything else is reported, never silently used.
OVERRIDE_KEYS = ("in_delta", "out_delta", "dur_delta", "crop", "frame", "transition", "text", "gain_db",
                 "volume_db", "mute", "trim_take", "freeze", "speed", "hidden", "size", "position", "fade",
                 "fade_in", "fade_out", "shift", "look", "color", "font", "duck", "on", "slot", "adjust", "move",
                 "place", "opacity", "from_delta", "to_delta", "style", "align", "motion", "element")
_APPLIES = {
    "shot_clip": {"in_delta", "out_delta", "dur_delta", "crop", "frame", "transition", "volume_db", "mute",
                  "trim_take", "freeze", "speed", "hidden", "slot", "adjust", "move"},
    "shot_hold": {"in_delta", "dur_delta", "crop", "frame", "transition", "trim_take", "hidden", "slot", "adjust", "move"},
    "shot_still": {"dur_delta", "crop", "frame", "transition", "hidden", "slot", "adjust", "move"},
    "card": {"dur_delta", "transition", "hidden", "color"},
    "layer_clip": {"in_delta", "out_delta", "crop", "frame", "volume_db", "mute", "trim_take", "hidden", "adjust", "place", "opacity",
                   "from_delta", "to_delta", "slot"},
    "layer_hold": {"in_delta", "crop", "frame", "trim_take", "hidden", "adjust", "place", "opacity",
                   "from_delta", "to_delta", "slot"},
    "layer_still": {"crop", "frame", "hidden", "adjust", "place", "opacity",
                   "from_delta", "to_delta", "slot"},
    "text_over": {"text", "size", "position", "fade", "hidden", "in_delta", "out_delta", "look", "color", "font",
                  "style", "align", "motion"},
    "text_at": {"text", "dur_delta", "size", "position", "fade", "hidden", "shift", "in_delta", "out_delta", "look",
                "color", "font", "style", "align", "motion"},
    "graphic_over": {"size", "position", "fade", "hidden", "in_delta", "out_delta", "style", "motion", "element",
                     "look", "color", "font"},
    "graphic_at": {"dur_delta", "size", "position", "fade", "hidden", "shift", "in_delta", "out_delta", "style",
                   "motion", "element", "look", "color", "font"},
    "audio": {"in_delta", "out_delta", "gain_db", "mute", "trim_take", "fade_in", "fade_out", "hidden", "shift", "duck", "on",
              "slot"},
}
_KIND_NAMES = {
    "shot_clip": "a shot of a clip", "shot_hold": "a held frame", "shot_still": "a shot of a still",
    "card": "a color screen", "layer_clip": "a layer of a clip", "layer_hold": "a layer holding a frame",
    "layer_still": "a layer of a still", "text_over": "text shown over items",
    "text_at": "text placed with at/dur", "audio": "an audio item",
    "graphic_over": "a graphic shown over items", "graphic_at": "a graphic placed with at/dur",
}
# How hand edits are laid over a program. A saved video keeps the rules it was saved under, so a
# finished video never changes when these do; everything new is made under the latest.
#   1  a trim made on another take is set aside; a sound moves with a shot only when it lies inside it
#   2  a shot keeps its length when another take is chosen; a sound moves with the shot it starts in and
#      ends with the video; words change over halfway through a dissolve instead of showing through each other
#   3  sound that adds up to more than full scale is held just under it instead of clipping; a trimmed shot
#      that plays its take whole keeps its length on a take of another length; sound and words written
#      at a fixed time stay with the shot they start in when a shot is trimmed; a picture that fills
#      another shape is cut around the faces in it; dark words have a light glow for a shadow; music in several stretches stays put when shots move;
#      wrapped words are spread evenly over their lines
#   4  a shot that ends at a set time keeps that end when its speed is changed, and shows more or less of its clip;
#      one that makes up for a longer shot before it keeps half a second instead of being squeezed to a flash
#   5  a see-through picture on top stays see-through while it wipes in
#   6  words are set in Inter by default (before, in Liberation Sans Bold); every text, under any rules, is drawn by doodla
#   7  music with a measured beat repeats on whole groups of four beats
RULES = 7
# Seconds a still, a held frame or a card added by hand is shown for.
ADDED_STILL = 3.0
# The hand edit of the video as a whole, kept beside the knobs: seconds it fades to black at its end.
END_FADE = "@end_fade"
END_FADE_MAX = 5.0
# The other one: the frame's size, [width, height], in place of the program's.
SHAPE = "@shape"
MIN_TEXT = 0.2
# The look captions start with, and the seconds those put in by hand stay after the last word.
CAPTION_LOOK = "bold_condensed"
CAPTION_REST = 0.4
# Seconds left of a shot that makes up for a longer one before it.
LEAST_LEFT = 0.5
# How a picture is adjusted, each from -1 to 1 with 0 for as it is, and how a shot moves over its picture.
ADJUSTMENTS = ("brightness", "contrast", "saturation", "warmth")
MOVES = ("in", "out", "left", "right")
MOVE_AMOUNT = 0.15
MOVE_RANGE = (0.02, 1.0)
# Seconds a shot goes on after the voice it lasts for, the slowest it plays to reach that, and how
# long one repeat of the music runs into the next.
VOICE_AIR = 0.6
SLOWEST = 0.8
MUSIC_LAP = 0.8
MUSIC_LEAST = 4.0
# A shot whose own sound comes out louder than this (LUFS) is taken for somebody speaking.
SPEAKING = -26.0
# Limits of the hand edits that take a number.
MAX_FREEZE = 10.0
SPEED_RANGE = (0.25, 4.0)
ZOOM_RANGE = (1.0, 8.0)
TEXT_SIZE_RANGE = (0.4, 3.0)
TEXT_FADE_MAX = 2.0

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


def _rt(v):
    """A time for the document: whole frames survive the rounding exactly."""
    return _r(v, 6)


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
        # Beats a minute and the time of each in the recording, for music with a steady beat.
        rhythm = data.get("rhythm") if isinstance(data.get("rhythm"), dict) else {}
        self.bpm = _maybe_float(rhythm.get("bpm"))
        self.beats = [float(t) for t in rhythm.get("beats") or []]
        self.effect = data.get("effect") is True  # music or an effect: nobody speaks in it
        # The words of a voice that was made from words; None for anything else.
        self.said = data.get("said") if isinstance(data.get("said"), str) else None
        # (word, start, end) in the recording, as they were heard in it; empty when that was not known when it came in.
        self.words = [(str(w[0]), float(w[1]), float(w[2])) for w in data.get("words") or []]
        # The same for a voice that came in before anybody listened to it, and has been listened to since.
        self.heard_since = [(str(w[0]), float(w[1]), float(w[2])) for w in data.get("heard_since") or []]
        self.quiet = data.get("quiet") is True  # listened to, and no words were heard in it
        # The middle of the faces in it, as fractions of the picture; None when there are none.
        focus = data.get("focus")
        self.focus = (float(focus[0]), float(focus[1])) if isinstance(focus, (list, tuple)) and len(focus) == 2 else None
        self.by_hand = data.get("by_hand") is True  # put into its slot by the person
        # How loud it is by itself (LUFS) and the part of it where anything is heard; None when unknown or silent.
        sound = data.get("sound") or {}
        self.lufs = _maybe_float(sound.get("lufs"))
        self.heard = (float(sound.get("from") or 0.0), float(sound.get("to") or 0.0)) if self.lufs is not None else None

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


class MusicCycle:
    """Offsets within one pass, shared by p.music, p.beats and the SDK."""

    def __init__(self, take, period, crossfade, offsets, *, aligned=False):
        self.period = period
        self.crossfade = crossfade
        self.offsets = offsets
        self.loop_beats = len(offsets) if aligned else None
        self.intro = offsets[0] if aligned else 0.0
        self.step = 60.0 / take.bpm if take.bpm else 0.5

    def beat_times(self, at):
        """Restart the grid at exactly the times p.music places the recording."""
        times = [at + turn * self.period + t for turn in range(math.ceil(900 / self.period)) for t in self.offsets]
        if not times:
            times = [at]
        # Preserve p.beats' extended grid when someone changes the take by hand.
        while len(times) < 2000:
            times.append(times[-1] + self.step)
        return [_r(t) for t in times]


def music_cycle(take, loop_beats=None, rules=RULES):
    """One pass shared by the cut grid and the music track, in source seconds.

    Play the intro once, then line up the first beat of each phrase. The
    overlap comes *after* the period. Subtracting it from the period would
    shift every repeat against the cuts.
    """
    if loop_beats is not None and (isinstance(loop_beats, bool) or not isinstance(loop_beats, int) or loop_beats < 1):
        raise ProgramError("loop_beats must be a positive whole number of beats, e.g. 16")
    a, b = take.heard or (0.0, take.duration or 0.0)
    beats = [t - a for t in take.beats if t >= a - 0.02]
    if beats and (rules >= 7 or loop_beats is not None):
        beats = [t for t in beats if t < b - a]
        # Automatic repeats use as much of the song as fits in whole bars.
        # A named phrase can have any meter. Leave sound for the crossfade.
        n = loop_beats if loop_beats is not None else (len(beats) - 1) // 4 * 4
        while 0 < n < len(beats):
            period = beats[n] - beats[0]
            lap = min(MUSIC_LAP, b - a - max(0.0, beats[0]) - period, period / 2)
            if lap >= 0.15:
                # An onset just before the audible start is the downbeat.
                # Clamp its cut, but measure the period before that clamp so
                # the error doesn't accumulate once per pass.
                return MusicCycle(take, period, lap, [max(0.0, t) for t in beats[:n]], aligned=True)
            if loop_beats is not None:
                break
            n -= 4
        beats = [max(0.0, t) for t in beats]
    period = max(1.0, b - a - MUSIC_LAP)
    return MusicCycle(take, period, MUSIC_LAP, [t for t in beats if t < period])


class Item:
    """What a declaration returns: where the item sits on the timeline."""

    def __init__(self, d):
        self._d = d

    id = property(lambda s: s._d["id"])
    start = property(lambda s: s._d["start"])
    duration = property(lambda s: s._d["duration"])
    end = property(lambda s: _rt(s._d["start"] + s._d["duration"]))
    track = property(lambda s: s._d["track"])

    def __repr__(self):
        return f"Item({self.id!r}, start={self.start}, duration={self.duration})"


def _intersect(a, b):
    x0, y0 = _bmax(a["x"], b["x"]), _bmax(a["y"], b["y"])
    x1, y1 = _bmin(a["x"] + a["w"], b["x"] + b["w"]), _bmin(a["y"] + a["h"], b["y"] + b["h"])
    if x1 - x0 <= 1e-6 or y1 - y0 <= 1e-6:
        return None
    return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


class Production:
    def __init__(self, meta, slots, edits, rules=None):
        self._rules = int(rules or RULES)
        # The program works in the size it was written for; what it places is moved into the frame's.
        self.width = int(meta["width"])
        self.height = int(meta["height"])
        self._w, self._h = self.width, self.height
        self.fps = meta["fps"]
        self._F = float(meta["fps"])
        self.background = meta["background"]
        self._slots = slots or {}
        edits = edits or {}
        self._overrides = dict(edits.get("overrides") or {})
        self._take_edits = dict(edits.get("takes") or {})
        self._values = dict(edits.get("params") or {})
        shape = self._values.get(SHAPE)
        if (isinstance(shape, (list, tuple)) and len(shape) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) and 16 <= v <= 7680 for v in shape)):
            self._w, self._h = shape[0] - shape[0] % 2, shape[1] - shape[1] % 2
        self._hand_order = edits.get("order")
        self._added = dict(edits.get("added") or {})
        # Sounds split by hand: id -> (take, where the part of the take it plays ended when it was split).
        # A trim is kept against the program's end, and that of music moves with the video's.
        self._split_out = {}
        for a in self._added.values():
            if isinstance(a, dict) and a.get("kind") == "audio" and isinstance(a.get("piece_of"), str) and a.get("was_out") is not None:
                self._split_out.setdefault(a["piece_of"], (a.get("take"), _ov_num(a, "was_out")))
        self._after = {}  # main-track items added by hand: id -> the item each follows, or None
        self._program_end = None  # where the program's own main track ended, in frames
        self._params = []
        self._param_names = {}
        self._items = {t: [] for t in TRACK_ORDER}
        self._decl = []
        self._ids = {}
        self._slots_used = {}
        self._warnings = []
        self._unheard = []  # media ids of voices whose words were asked for and are not known
        self._end_fade = 0.0
        self._music = []  # music laid under the finished video, once its length and voices are known
        self._music_loops = []
        self._beat_grids = {}
        self._cursor = 0  # where the main track ends, in frames
        self._made_end = 0.0  # where it would, in seconds, without lengths changed by hand
        self._last_main = None

    # ---- the frame grid ---------------------------------------------------------------

    def _fr(self, seconds):
        """Whole timeline frames nearest to a length in seconds."""
        return int(math.floor(float(seconds) * self._F + 0.5 + 1e-9))

    def _sec(self, frames):
        return _rt(frames / self._F)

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

    def _in_frame(self, box):
        """A box the program placed, in a frame that was given another shape."""
        if (self._w, self._h) == (self.width, self.height):
            return box
        sx, sy = self._w / self.width, self._h / self.height
        return {"x": _r(box["x"] * sx, 2), "y": _r(box["y"] * sy, 2), "w": _r(box["w"] * sx, 2), "h": _r(box["h"] * sy, 2)}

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
        return self._sec(self._cursor)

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

    def _own_slot(self, ov, slot):
        """The slot of an item: one of its own once the person put another clip in it and others play the same one."""
        own = ov.get("slot")
        return own if isinstance(own, str) and own in self._slots else slot

    def _check_keys(self, id, ov, kind):
        extra = sorted(k for k in ov if k not in _APPLIES[kind])
        if extra:
            self._warnings.append(f"'{id}' is {_KIND_NAMES[kind]}, so these hand edits do not apply to it: "
                                  f"{', '.join(extra)}")

    def _trims_apply(self, id, ov, take, keys):
        """Whether the trims in `ov` belong to `take`. A trim made on another take is set aside."""
        tt = ov.get("trim_take")
        if tt is None or tt == take.id:
            return True
        if any(k in ov and _ov_num(ov, k) for k in keys):
            self._warnings.append(f"'{id}': the hand trim was made on take '{tt}', so it is set aside while "
                                  f"take '{take.id}' is chosen")
        return False

    def _framing(self, id, ov, applies, fit, edited):
        """The item's fit mode, zoom and position within its area, with the hand edit applied."""
        frame = {"mode": fit, "zoom": 1.0, "x": 0.0, "y": 0.0}
        if "frame" not in ov or "frame" not in applies or ov["frame"] is None:
            return frame
        f = ov["frame"]
        if not isinstance(f, dict):
            self._warnings.append(f"'{id}': the hand framing is not valid and was set aside")
            return frame
        if f.get("mode") in FIT_MODES:
            frame["mode"] = f["mode"]
        elif f.get("mode") is not None:
            self._warnings.append(f"'{id}': the hand framing mode {f.get('mode')!r} is unknown and was set aside")
        for key, lo, hi in (("zoom",) + ZOOM_RANGE, ("x", -1.0, 1.0), ("y", -1.0, 1.0)):
            if key in f and f[key] is not None:
                if isinstance(f[key], bool) or not isinstance(f[key], (int, float)) or not math.isfinite(f[key]):
                    self._warnings.append(f"'{id}': the hand framing {key} is not a number and was set aside")
                    continue
                frame[key] = _r(_bmin(_bmax(float(f[key]), lo), hi), 4)
        edited.append("frame")
        return frame

    def _placed(self, id, place, crop, take, area, framing):
        """(area, crop, framing) of a picture on top that was placed by hand: over the whole frame, or with what
        is seen of it at a center and a width given as fractions of the frame. It may reach past the frame."""
        plain = {"mode": "fill", "zoom": 1.0, "x": 0.0, "y": 0.0}
        if place == {"full": True}:
            return {"x": 0.0, "y": 0.0, "w": float(self._w), "h": float(self._h)}, crop, plain
        x, y, w = (_num(place.get(k), f"place {k}", minimum=lo, maximum=hi)
                   for k, lo, hi in (("x", -1.0, 2.0), ("y", -1.0, 2.0), ("w", 0.02, 4.0)))
        seen, seen_crop, _ = self._place_picture(crop, take, area, framing)
        wide = w * self._w
        high = wide * seen["h"] / seen["w"]
        return {"x": x * self._w - wide / 2, "y": y * self._h - high / 2, "w": wide, "h": high}, seen_crop, plain

    def _adjusted(self, id, ov, applies, asked, edited):
        """The picture's adjustments that are not zero, with the hand edit in place of the program's."""
        asked = _adjust(asked, f"'{id}' adjust")
        if "adjust" not in ov or "adjust" not in applies or ov["adjust"] is None:
            return asked, asked
        try:
            hand = _adjust(ov["adjust"], "adjust")
        except ProgramError as e:
            self._warnings.append(f"'{id}': the hand adjustment was set aside ({e})")
            return asked, asked
        edited.append("adjust")
        return asked, hand

    def _moved(self, id, ov, applies, asked, edited):
        """How the shot moves over its picture, or None, with the hand edit in place of the program's."""
        asked = _move(asked, f"'{id}' move")
        if "move" not in ov or "move" not in applies or ov["move"] is None:
            return asked, asked
        try:
            hand = _move(ov["move"], "move")
        except ProgramError as e:
            self._warnings.append(f"'{id}': the hand-set movement was set aside ({e})")
            return asked, asked
        edited.append("move")
        return asked, hand

    @staticmethod
    def _keep_faces(take, area, frame, hand):
        """Where a good part of the picture is cut away, cut it around the people in it, unless it was placed by hand."""
        s = _bmax(area["w"] / take.width, area["h"] / take.height) * frame["zoom"]
        for key, size, room, at, want in (("x", take.width * s, area["w"], take.focus[0], 0.5),
                                          ("y", take.height * s, area["h"], take.focus[1], 0.42)):
            if hand.get(key) is None and size - room > 0.15 * room:
                frame[key] = _r(_bmin(_bmax(2 * (at * size - want * room) / (size - room) - 1, -1.0), 1.0), 4)

    def _place_picture(self, crop, take, area, frame):
        """(box, crop, picture): the cropped picture fitted to or filling `area`, then zoomed and moved.

        The picture keeps its shape. Whatever of it falls outside the area is cropped away, so the
        box returned always has the shape of the crop returned. `picture` is the whole picture's
        rect before that, which may reach past the area.
        """
        cw, ch = crop["w"] * take.width, crop["h"] * take.height
        aw, ah = area["w"], area["h"]
        s = (_bmax if frame["mode"] == "fill" else _bmin)(aw / cw, ah / ch) * frame["zoom"]
        pw, ph = cw * s, ch * s
        pic = {"x": area["x"] + (aw - pw) * (1 + frame["x"]) / 2, "y": area["y"] + (ah - ph) * (1 + frame["y"]) / 2,
               "w": pw, "h": ph}
        vis = _intersect(pic, area) or pic
        out_crop = {
            "x": crop["x"] + crop["w"] * (vis["x"] - pic["x"]) / pw,
            "y": crop["y"] + crop["h"] * (vis["y"] - pic["y"]) / ph,
            "w": crop["w"] * vis["w"] / pw,
            "h": crop["h"] * vis["h"] / ph,
        }
        out_crop = {k: _r(_bmin(_bmax(v, 0.0), 1.0), 6) for k, v in out_crop.items()}
        box = {k: _r(vis[k], 2) for k in ("x", "y", "w", "h")}
        return box, out_crop, {k: _r(pic[k], 2) for k in ("x", "y", "w", "h")}

    def _gain(self, id, take, level, gain_db):
        """The gain that brings a take to `level` LUFS, plus `gain_db`."""
        if level is None:
            return gain_db
        level = _num(level, f"'{id}' level", minimum=-70.0, maximum=0.0)
        if take.lufs is None:
            return gain_db  # nothing to hear, or never measured
        # A whisper of room tone is not lifted all the way: that is mostly hiss.
        return _bmin(_bmax(gain_db + _bmin(level - take.lufs, 18.0), -80.0), 24.0)

    def _wanted(self, id, last):
        """Seconds of what something is to last for: a number, or a voice and a little air."""
        if isinstance(last, Take):
            if last.duration is None:
                raise ProgramError(f"'{id}': last= takes seconds, a sound or a take of one")
            return (last.heard[1] if last.heard else last.duration) + VOICE_AIR
        if isinstance(last, Item):
            return last.duration + VOICE_AIR
        return _num(last, f"'{id}' last", minimum=0.05, maximum=3600.0)

    def _until(self, id, until, transition, ov):
        """Seconds the next item lasts so that it ends at the time `until`, however long what comes before it is."""
        end = _num(until, f"'{id}' until", minimum=0.0)
        start = self._cursor / self._F
        by_hand = isinstance(ov.get("transition"), dict)
        tr = _transition(ov["transition"] if by_hand else transition, f"'{id}' transition")
        if self._cursor and tr["kind"] in ("dissolve", "wipe"):
            start -= tr["duration"]
        if self._rules >= 4:
            # As the program made it, before anything was changed by hand: longer than that it never gets here.
            made = _transition(transition, f"'{id}' transition")
            was = self._made_end - (made["duration"] if self._made_end and made["kind"] in ("dissolve", "wipe") else 0.0)
            trimmed = _bmax(0.0, _ov_num(ov, "in_delta") - _ov_num(ov, "out_delta") - _ov_num(ov, "dur_delta"))
            least = _bmin(LEAST_LEFT + trimmed / (_hand_speed(ov) or 1.0), end - was)
            # Less by a frame is only the frame grid.
            if end - start < least - 1.5 / self._F:
                return least
        if end - start < 0.2:
            self._warnings.append(f"'{id}' would have to end at {end:g}s but starts at {_r(start, 2):g}s, so it is shown for a moment only")
        return _bmax(0.2, end - start)

    def beats(self, slot, *, at=0.0, loop_beats=None):
        """The times in the video of the beats of music laid with p.music(id, slot, at=at)."""
        take = self.take(slot)
        at = _num(at, "p.beats at", minimum=0.0)
        cycle = music_cycle(take, loop_beats, self._rules)
        self._beat_grids[slot, at] = cycle.period
        if not cycle.offsets:
            # Other music may be put in by hand: the cuts stay about where they are then.
            self._warnings.append(f"take '{take.id}' of slot '{slot}' has no steady beat, so p.beats counts one every {cycle.step:g}s")
        return cycle.beat_times(at)

    def _lasting(self, id, slot, src, last):
        """(src, dur, hold after): the part of a clip, its length and the held end that make it `last` seconds.

        A longer clip is cut; a shorter one is slowed a little, then holds its last frame.
        """
        want = self._wanted(id, last)
        take = self.take(slot)
        if take.kind == "still" or take.duration is None:
            return src, want, 0.0
        a, b = 0.0, take.duration
        if src is not None:
            if not isinstance(src, (tuple, list)) or len(src) != 2:
                raise ProgramError(f"'{id}': src must be (start, end) in seconds of the take, got {src!r}")
            a, b = _bmax(0.0, _num(src[0], f"'{id}' src start")), _bmin(take.duration, _num(src[1], f"'{id}' src end"))
        have = b - a
        if have >= want:
            return (a, a + want), None, 0.0
        dur = _bmin(want, have / SLOWEST)
        return (a, b), dur, want - dur

    def _picture(self, id, slot, line, ov, *, src, dur, hold, crop, box, fit, role, freeze_for=0.0, adjust=None, move=None):
        """Resolve a picture item: what the program asked for, then the hand edits for this id."""
        take = self.take(slot)
        if take.kind == "audio":
            raise ProgramError(f"'{id}' uses slot '{slot}', which holds sound; use p.audio for it")
        if fit not in FIT_MODES:
            raise ProgramError(f"'{id}': fit must be \"fill\" or \"fit\", got {fit!r}")
        if not take.width or not take.height:
            raise ProgramError(f"'{id}': take '{take.id}' of slot '{slot}' has no picture size")
        edited = []
        is_still = take.kind == "still"
        hold = bool(hold) or is_still
        frame = 1.0 / (take.fps or self.fps)
        if is_still:
            src_in = src_out = 0.0
            if dur is None and role == "shot":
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
                if dur is None and role == "shot":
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
        applies = _APPLIES[role_kind]
        if hold:
            speed = 0.0
        elif dur is not None:
            speed = (src_out - src_in) / dur
        else:
            speed = 1.0
        base = {"src_in": _r(src_in), "src_out": _r(src_out), "crop": dict(crop)}
        if role == "shot":
            base["duration"] = _rt(dur if (hold or dur is not None) else src_out - src_in)

        # Hand trims are offsets from what the program asked for, so they keep meaning the same
        # thing after the program changes. Which part of the take they picked belongs to the take they
        # were made on; the length they gave the shot stays when another take is chosen.
        if self._rules < 2:
            trims_ok = is_still or self._trims_apply(id, ov, take, ("in_delta", "out_delta", "freeze"))
        else:
            trims_ok = is_still or ov.get("trim_take") in (None, take.id)
        if self._rules >= 2 and not trims_ok and not hold and "out_delta" in applies:
            longer = _ov_num(ov, "out_delta") - _ov_num(ov, "in_delta")
            if self._rules >= 3 and src is None:
                # Played whole, the takes differ in length: the length it had is counted from the one it was trimmed on.
                was = next((t for t in self._slots[slot].get("takes") or [] if t.get("id") == ov.get("trim_take")), None)
                if was and was.get("duration"):
                    longer += float(was["duration"]) - take.duration
            if longer:
                src_out = _bmin(_bmax(src_out + longer, src_in + frame), take.duration)
                edited.append("out_delta")
        if trims_ok and not is_still and ("in_delta" in ov or "out_delta" in ov) and "in_delta" in applies:
            di = _ov_num(ov, "in_delta")
            do = _ov_num(ov, "out_delta") if "out_delta" in applies else 0.0
            if hold:
                if di:
                    src_in = src_out = _bmin(_bmax(src_in + di, 0.0), _bmax(0.0, take.duration - frame))
                    edited.append("in_delta")
            elif di or do:
                a = _bmin(_bmax(src_in + di, 0.0), take.duration - frame)
                b = _bmin(_bmax(src_out + do, a + frame), take.duration)
                src_in, src_out = a, b
                if di:
                    edited.append("in_delta")
                if do:
                    edited.append("out_delta")

        d = {"id": id, "kind": kind, "slot": slot, "take": take.id,
             "media_id": take.media_id, "media_hash": take.media_hash,
             "media_width": take.width, "media_height": take.height,
             "hold": hold, "opacity": 1.0, "media_duration": take.duration, "has_audio": take.has_audio,
             "edited": edited, "base": base, "line": line, "ov": ov, "_role": role_kind}

        if role == "shot":
            keep_speed = not hold and abs(speed - 1.0) < 1e-9
            duration = dur if hold else (src_out - src_in) / speed
            if "dur_delta" in ov and "dur_delta" in applies:
                dd = _ov_num(ov, "dur_delta")
                if dd:
                    duration = _bmax(1.0 / self._F, duration + dd)
                    if not hold:
                        speed = (src_out - src_in) / duration
                        keep_speed = abs(speed - 1.0) < 1e-9
                    edited.append("dur_delta")
            if "speed" in ov and "speed" in applies and ov["speed"] is not None:
                sv = ov["speed"]
                if isinstance(sv, bool) or not isinstance(sv, (int, float)) or not math.isfinite(sv) or sv <= 0:
                    self._warnings.append(f"'{id}': the hand-set speed is not a number and was set aside")
                else:
                    speed = _bmin(_bmax(float(sv), SPEED_RANGE[0]), SPEED_RANGE[1])
                    duration = (src_out - src_in) / speed
                    keep_speed = True
                    edited.append("speed")
            nf = _bmax(1, self._fr(duration))
            if not hold:
                if keep_speed:
                    # The speed stays exact; the out point moves to the frame grid (never past the take).
                    cap = int(math.floor((take.duration - src_in) / speed * self._F + 1e-3))
                    if nf > cap:
                        nf = _bmax(1, cap)
                    src_out = src_in + nf / self._F * speed
                else:
                    speed = (src_out - src_in) / (nf / self._F)
            freeze = self._fr(freeze_for)
            if trims_ok and "freeze" in ov and "freeze" in applies:
                fz = _bmin(_bmax(_ov_num(ov, "freeze"), 0.0), MAX_FREEZE)
                freeze = self._fr(fz)
                if freeze:
                    edited.append("freeze")
            d.update(src_in=_r(src_in, 6), src_out=_r(src_out, 6), speed=_r(speed, 6),
                     freeze=self._sec(freeze), _nf=nf + freeze)
            d["duration"] = self._sec(nf + freeze)
        else:
            d.update(src_in=_r(src_in, 6), src_out=_r(src_out, 6), speed=_r(speed, 6), freeze=0.0)
            d["_win"] = (src_in, src_out, speed)

        # Framing: the program's box is an area; the picture keeps its shape inside it.
        c = ov.get("crop") if "crop" in applies else None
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
        area = {"x": 0.0, "y": 0.0, "w": float(self._w), "h": float(self._h)} if box is None \
            else self._in_frame(_box(box, f"'{id}' box"))
        framing = self._framing(id, ov, applies, fit, edited)
        hand = ov.get("frame") if isinstance(ov.get("frame"), dict) else {}
        whole = crop == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
        faces = self._rules >= 3 and take.focus and whole
        if faces and framing["mode"] == "fill":
            self._keep_faces(take, area, framing, hand)
        if "place" in applies and ov.get("place") is not None:
            try:
                area, crop, framing = self._placed(id, ov["place"], crop, take, area, framing)
                edited.append("place")
                if faces and ov["place"] == {"full": True}:
                    self._keep_faces(take, area, framing, {})
            except (AttributeError, ProgramError):
                self._warnings.append(f"'{id}': where it was placed by hand is not valid and was set aside")
        out_box, out_crop, picture = self._place_picture(crop, take, area, framing)
        d.update(crop=out_crop, box=out_box, area={k: _r(area[k], 2) for k in ("x", "y", "w", "h")},
                 frame=framing, source_crop=dict(crop), picture=picture)
        for key, (made, now) in (("adjust", self._adjusted(id, ov, applies, adjust, edited)),
                                 ("move", self._moved(id, ov, applies, move, edited))):
            if made:
                base[key] = made
            if now:
                d[key] = now
        return d

    def _fit_layer(self, d, frames):
        """Lay a layer's clip over `frames` timeline frames: at its own speed, holding its last frame."""
        d["_nf"] = frames
        d["duration"] = self._sec(frames)
        if d["hold"]:
            return
        a, b, speed = d["_win"]
        play = _bmax(1, int(math.floor((b - a) / speed * self._F + 1e-3)))
        if play >= frames:
            d["src_out"] = _r(a + frames / self._F * speed, 6)
            d["freeze"] = 0.0
        else:
            d["src_out"] = _r(a + play / self._F * speed, 6)
            d["freeze"] = self._sec(frames - play)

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

    def _transition_frames(self, tr):
        """A transition's length in whole frames (a dip in an even number, so each half is whole)."""
        if tr["kind"] == "cut":
            return 0
        if tr["kind"] == "dip":
            return 2 * self._fr(tr["duration"] / 2)
        return self._fr(tr["duration"])

    def _lay(self, d, prev, cursor, warn):
        """Place a main-track item after `prev`, whose end is at frame `cursor`. Returns the new end."""
        tr = dict(d["_tr"])
        if prev is None:
            tr = {"kind": "cut", "duration": 0.0}
        f = self._transition_frames(tr)
        if f > 0:
            # Never overlap a third shot: what the previous shot already spends on its own way
            # in is not available to this transition.
            ptr = prev["transition"]
            used = prev["_trf"] if ptr["kind"] in ("dissolve", "wipe") else prev["_trf"] // 2
            room = _bmin(prev["_nf"] - used, d["_nf"])
            if tr["kind"] == "dip":
                limit = 2 * int(math.floor(0.8 * room + 1e-9))
            else:
                limit = int(math.floor(0.8 * room + 1e-9))
            if f > limit:
                f = _bmax(0, limit)
                if f > 0:
                    tr["asked"] = tr["duration"]
                if warn:
                    self._warnings.append(f"the {tr['kind']} into '{d['id']}' was shortened from {tr['duration']:g}s "
                                          f"to {self._sec(f):g}s to fit the shots around it")
            if f <= 0:
                tr = {"kind": "cut", "duration": 0.0}
            else:
                tr["duration"] = self._sec(f)
        d["_trf"] = f
        start = cursor - f if tr["kind"] in ("dissolve", "wipe") else cursor
        if tr["kind"] == "dip":
            prev["out"] = {"kind": "dip", "duration": self._sec(f // 2), "color": tr["color"]}
        d["transition"] = tr
        d["out"] = None
        d["_sf"] = start
        d["start"] = self._sec(start)
        return start + d["_nf"]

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
        d["_tr"] = tr
        d["_hidden"] = ov.get("hidden") is True and "hidden" in _APPLIES[d["_role"]]
        if d["_hidden"]:
            d["edited"].append("hidden")
        d["track"] = "V1"
        # A shot nobody named is called by its place, which is only known once the order is.
        # Nor is one by the name of what it showed before another clip was swapped in.
        swapped = d["kind"] != "card" and (d["id"] not in self._added or ov.get("slot")) and self.take(d["slot"]).by_hand
        d["_unnamed"] = swapped or (d["kind"] != "card" and not label and _names_nothing(d["id"]))
        d["label"] = "Shot" if d["_unnamed"] else label or _id_label(d["id"])
        prev = self._last_main._d if self._last_main is not None else None
        self._cursor = self._lay(d, prev, self._cursor, warn=False)
        made = d["base"]["transition"]
        start = self._made_end - (made["duration"] if self._made_end and made["kind"] in ("dissolve", "wipe") else 0.0)
        self._made_end = d["_until"] if d.get("_until") is not None else start + d["base"]["duration"] + (d.get("_rest") or 0.0)
        self._items["V1"].append(d)
        self._decl.append(d)
        self._last_main = Item(d)
        return self._last_main

    def shot(self, id, slot, *, src=None, dur=None, hold=False, crop=None, box=None, fit="fill",
             transition=None, volume_db=0.0, mute=False, label=None, last=None, level=None, until=None, adjust=None,
             move=None):
        """The next item on the main track. It starts where the previous one ends."""
        line = _caller_line()
        ov = self._claim(id, line)
        slot = self._own_slot(ov, slot)
        if until is not None:
            if last is not None:
                raise ProgramError(f"'{id}': give either until= or last=")
            last = self._until(id, until, transition, ov)
        rest = 0.0
        if last is not None:
            if dur is not None or hold:
                raise ProgramError(f"'{id}': give either last= or dur=, and no hold=")
            src, dur, rest = self._lasting(id, slot, src, last)
            speed = _hand_speed(ov) if until is not None and self._rules >= 4 else None
            if speed and self.take(slot).kind == "clip" and self.take(slot).duration:
                # The cut stays: at another speed it shows more or less of the clip.
                want, a = self._wanted(id, last), src[0] if src else 0.0
                b = _bmin(self.take(slot).duration, a + want * speed)
                shown = self._fr(want)
                there = int(math.floor((self.take(slot).duration - a) / speed * self._F + 1e-3))
                played = _bmin(shown, _bmax(1, _bmin(self._fr((b - a) / speed), there)))
                src, dur, rest = (a, b), None, self._sec(shown - played)
        d = self._picture(id, slot, line, ov, src=src, dur=dur, hold=hold, crop=crop, box=box, fit=fit,
                          role="shot", freeze_for=rest, adjust=adjust, move=move)
        self._check_keys(id, ov, d["_role"])
        self._sound(d, ov, self._gain(id, self.take(slot), level, volume_db), mute, d["_role"])
        d["_rest"] = rest
        if until is not None:
            d["until"] = True  # it makes up for what the shot before it gains or loses
            d["_until"] = until
        return self._place_main(d, transition, ov, label)

    def card(self, id, *, dur=None, last=None, color="#000000", transition=None, label=None, until=None):
        """A main-track item that is a solid color."""
        line = _caller_line()
        ov = self._claim(id, line)
        if until is not None and last is None:
            last = self._until(id, until, transition, ov)
        if (dur is None) == (last is None):
            raise ProgramError(f"'{id}' needs dur= (seconds on screen) or last= (a voice it lasts for)")
        if dur is None:
            dur = self._wanted(id, last)
        self._check_keys(id, ov, "card")
        dur = _num(dur, f"'{id}' dur")
        if dur < 1.0 / self.fps - 1e-6:
            raise ProgramError(f"'{id}': dur={dur:g} is shorter than one frame ({1.0 / self.fps:.4f}s)")
        color = _color(color, f"'{id}' color")
        edited = []
        base = {"duration": _rt(dur)}
        if "dur_delta" in ov:
            dd = _ov_num(ov, "dur_delta")
            if dd:
                dur = _bmax(1.0 / self._F, dur + dd)
                edited.append("dur_delta")
        if isinstance(ov.get("color"), str):
            try:
                color = _color(ov["color"], "color")
                edited.append("color")
            except ProgramError:
                self._warnings.append(f"'{id}': the hand-picked color is not valid and was set aside")
        nf = _bmax(1, self._fr(dur))
        d = {"id": id, "kind": "card", "color": color, "duration": self._sec(nf), "_nf": nf, "opacity": 1.0,
             "edited": edited, "base": base, "line": line, "ov": ov, "_role": "card"}
        if until is not None:
            d["until"] = True
            d["_until"] = until
        return self._place_main(d, transition, ov, label)

    def _span(self, items):
        """(start frame, end frame) covered by items already placed."""
        return (_bmin(self._fr(i.start) for i in items), _bmax(self._fr(i.end) for i in items))

    def layer(self, id, slot, *, over, src=None, dur=None, hold=False, crop=None, box=None, fit="fit", opacity=1.0,
              label=None, adjust=None):
        """A second picture above the main track for exactly as long as `over` runs.

        The clip plays at its own speed and holds its last frame if it is shorter; dur= retimes
        the part of the clip it uses to that length.
        """
        line = _caller_line()
        ov = self._claim(id, line)
        slot = self._own_slot(ov, slot)
        items = _items_of(over, f"'{id}' over")
        sf, ef = self._span(items)
        if ef - sf < 1:
            raise ProgramError(f"'{id}' would be shown for less than a frame")
        d = self._picture(id, slot, line, ov, src=src, dur=dur, hold=hold, crop=crop, box=box, fit=fit,
                          role="layer", adjust=adjust)
        self._check_keys(id, ov, d["_role"])
        opacity = _num(opacity, f"'{id}' opacity", minimum=0.0, maximum=1.0)
        d["base"]["opacity"] = _r(opacity, 4)
        if ov.get("opacity") is not None:
            opacity = _bmin(_bmax(_ov_num(ov, "opacity"), 0.0), 1.0)
            d["edited"].append("opacity")
        d["opacity"] = _r(opacity, 4)
        d["_sf"], d["start"] = sf, self._sec(sf)
        self._fit_layer(d, ef - sf)
        d["base"]["duration"] = d["duration"]
        # A layer is silent unless a hand edit turns its sound on.
        self._sound(d, ov, 0.0, True, d["_role"])
        first = _bmin(items, key=lambda i: i.start)
        d["follows"] = first.id
        d["over"] = [i.id for i in items]
        d["track"] = "V2"
        d["label"] = label or _id_label(id)
        self._items["V2"].append(d)
        self._decl.append(d)
        return Item(d)

    def text(self, id, text, *, over=None, at=None, dur=None, style="caption", size=None, color=None,
             align=None, position=None, font=None, fade=None, look=None, label=None, weight=None, italic=None,
             caps=None, tracking=None, line_height=None, wrap=None, fill=None, stroke=None, shadow=None, box=None,
             glow=None, long_shadow=None, knockout=None, emphasis=None, enter=None, exit=None, motion=None):
        """Text above everything, across `over` (an item or a list of items) or at `at` for `dur`."""
        line = _caller_line()
        ov = self._claim(id, line)
        if not isinstance(text, str):
            raise ProgramError(f"'{id}': text must be a string, got {text!r}")
        if style not in TEXT_STYLES:
            raise ProgramError(f"'{id}': style {style!r} is unknown; use one of: {', '.join(TEXT_STYLES)}")
        if align is not None and align not in TEXT_ALIGNS:
            raise ProgramError(f"'{id}': align {align!r} is unknown; use one of: {', '.join(TEXT_ALIGNS)}")
        if look is not None and _looks.look_name(look) is None:
            raise ProgramError(f"'{id}': look {look!r} is unknown; use one of: {', '.join(_looks.LOOKS)}")
        given = {k: v for k, v in (("weight", weight), ("italic", italic), ("caps", caps), ("tracking", tracking),
                                   ("line_height", line_height), ("wrap", wrap), ("fill", fill), ("stroke", stroke),
                                   ("shadow", shadow), ("box", box), ("glow", glow), ("long_shadow", long_shadow),
                                   ("knockout", knockout), ("emphasis", emphasis)) if v is not None}
        # Every text is drawn by doodla. Before rules 6, words that asked for nothing only the new way draws
        # were set in one font file by default and keep it; their old looks and font files map onto today's
        # (looks.OLD_LOOKS, looks.OLD_FONTS). Words that asked for more were drawn the new way then already.
        new_font = font is not None and font in _looks.FONTS and font not in _looks.OLD_FONTS
        hand_new = ov.get("style") is not None or (ov.get("look") is not None and ov["look"] not in TEXT_LOOKS) \
            or (isinstance(ov.get("font"), str) and ov["font"] in _looks.FONTS)
        moving = enter is not None or exit is not None or motion is not None or ov.get("motion") is not None
        old_way = self._rules < 6 and not (given or new_font or hand_new or moving
                                           or (look is not None and look not in TEXT_LOOKS))
        if color is not None:
            given.setdefault("fill", _color(color, f"'{id}' color"))
        if font is not None:
            given["font"] = font
        elif old_way:
            given["font"] = OLD_DEFAULT_FONT
        if size is None:
            px = _bmax(8, int(round(STYLE_SIZES[style] * self.height)))
        else:
            px = int(round(_num(size, f"'{id}' size", minimum=4, maximum=self.height)))
        if position is not None:
            if not isinstance(position, (tuple, list)) or len(position) != 2:
                raise ProgramError(f"'{id}': position must be (x, y) fractions of the frame, got {position!r}")
            position = [_r(_num(position[0], f"'{id}' position x"), 4), _r(_num(position[1], f"'{id}' position y"), 4)]
        if fade is not None:
            fade = _num(fade, f"'{id}' fade", minimum=0.0, maximum=10.0)
        edited = []
        if over is not None:
            if at is not None or dur is not None:
                raise ProgramError(f"'{id}': give either over= or at= with dur=, not both")
            items = _items_of(over, f"'{id}' over")
            sf, ef = self._span(items)
            over_ids = [i.id for i in items]
            role = "text_over"
            base = {"text": text}
        else:
            if at is None or dur is None:
                raise ProgramError(f"'{id}' needs over= (an item or list of items) or both at= and dur=")
            start = _num(at, f"'{id}' at", minimum=0.0)
            d0 = _num(dur, f"'{id}' dur", minimum=0.0)
            sf = self._fr(start)
            base = {"text": text, "duration": _rt(d0)}
            if "dur_delta" in ov:
                dd = _ov_num(ov, "dur_delta")
                if dd:
                    d0 = _bmax(1.0 / self._F, d0 + dd)
                    edited.append("dur_delta")
            if "shift" in ov:
                sf = _bmax(0, self._fr(start + _ov_num(ov, "shift")))
                edited.append("shift")
            ef = sf + self._fr(d0)
            over_ids = []
            role = "text_at"
        self._check_keys(id, ov, role)
        if "text" in ov:
            if isinstance(ov["text"], str):
                text = ov["text"]
                edited.append("text")
            else:
                self._warnings.append(f"'{id}': the hand-edited text is not a string and was set aside")
        # What the program gave it, by which words of one kind are told apart: a step's number from its caption.
        base["position"] = list(position) if position is not None else None
        # What a copy of them needs to start from the same.
        base["size"], base["fade"] = px, fade
        mult = 1.0
        if "size" in ov and ov["size"] is not None:
            if isinstance(ov["size"], bool) or not isinstance(ov["size"], (int, float)) or not math.isfinite(ov["size"]):
                self._warnings.append(f"'{id}': the hand-set size is not a number and was set aside")
            else:
                mult = _r(_bmin(_bmax(float(ov["size"]), TEXT_SIZE_RANGE[0]), TEXT_SIZE_RANGE[1]), 4)
                edited.append("size")
        if "position" in ov and ov["position"] is not None:
            pos = ov["position"]
            if (isinstance(pos, (list, tuple)) and len(pos) == 2
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in pos)):
                position = [_r(_bmin(_bmax(float(v), 0.0), 1.0), 4) for v in pos]
                edited.append("position")
            else:
                self._warnings.append(f"'{id}': the hand-set position is not [x, y] and was set aside")
        if "fade" in ov and ov["fade"] is not None:
            if isinstance(ov["fade"], bool) or not isinstance(ov["fade"], (int, float)) or not math.isfinite(ov["fade"]):
                self._warnings.append(f"'{id}': the hand-set fade is not a number and was set aside")
            else:
                fade = _bmin(_bmax(float(ov["fade"]), 0.0), TEXT_FADE_MAX)
                edited.append("fade")
        if ov.get("align") is not None:
            if ov["align"] in TEXT_ALIGNS:
                align = ov["align"]
                edited.append("align")
            else:
                self._warnings.append(f"'{id}': the hand-set alignment is unknown and was set aside")
        look, drawn_style, align = self._text_look(id, ov, look, given, align, edited, old_way)
        color = _looks.first_color(drawn_style["fill"])
        font = drawn_style["font"]
        if ef - sf < 1:
            self._warnings.append(f"'{id}' is shown for less than a frame")
        # Words keep their size against the frame's short side.
        px *= _bmin(self._w, self._h) / _bmin(self.width, self.height)
        font_size = int(_bmin(_bmax(4, round(px * mult)), self._h))
        d = {"id": id, "label": label or _words_label(text), "kind": "text", "track": "text", "text": text, "style": style,
             "size": mult, "font_size": font_size, "color": color, "align": align, "position": position,
             "placed": position, "look": look, "font": font, "start": self._sec(sf), "duration": self._sec(_bmax(0, ef - sf)), "over": over_ids,
             "fade_in": 0.0, "fade_out": 0.0, "_fade": fade, "_at": at, "_sf": sf, "_nf": _bmax(0, ef - sf),
             "edited": edited, "base": base, "line": line, "ov": ov}
        d["draw"] = "doodla"
        d["look_style"] = drawn_style
        d["motion"] = self._item_motion(id, ov, enter, exit, motion, drawn_style, self._sec(sf), edited)
        self._items["text"].append(d)
        self._decl.append(d)
        return Item(d)

    def _item_motion(self, id, ov, enter, exit, motion, style, start, edited):
        """How a drawn item moves, in layers: enter and exit presets written out as keyframes, the program's
        own keyframes over them, then what was changed by hand (another preset, or keyframes of a property).
        """
        what = f"'{id}'"
        own, by = {}, None
        try:
            if motion is not None:
                if not isinstance(motion, dict):
                    raise ProgramError(f"{what}: motion must be a dict of keyframes by property, like "
                                       f"{{\"scale\": [(0, 0.8), (0.4, 1.0, \"overshoot\")]}}")
                by = motion.get("by")
                for prop, ks in motion.items():
                    if prop != "by":
                        own[prop] = _motion.check_keys(prop, ks, what)
            presets = {"enter": self._preset_of(what, "enter", enter, style, start),
                       "exit": self._preset_of(what, "exit", exit, style, start)}
        except _motion.MotionError as exc:
            raise ProgramError(str(exc)) from None
        hand = ov.get("motion")
        hand_keys = {}
        if hand is not None:
            try:
                if not isinstance(hand, dict) or set(hand) - {"enter", "exit", "keys", "by", "times"}:
                    raise _motion.MotionError("not a motion")
                for side in ("enter", "exit"):
                    if side in hand:
                        presets[side] = self._preset_of(what, side, hand[side] or None, style, start)
                for prop, ks in (hand.get("keys") or {}).items():
                    hand_keys[prop] = _motion.check_keys(prop, ks, what) if ks else []
                if hand.get("by") is not None:
                    by = hand["by"]
                times = _motion.check({"times": hand.get("times")}, what).get("times")
                if times and presets.get("enter"):
                    # A copy of words that came in as a voice said them: at the same moments, without the voice.
                    keys, _by, given, _times = presets["enter"]
                    presets["enter"] = ({p: k for p, k in keys.items() if p != "reveal"}, "words", given, times)
                edited.append("motion")
            except (_motion.MotionError, ProgramError):
                self._warnings.append(f"{what}: the hand-set motion is not usable and was set aside")
        return self._built_motion(what, presets, own, hand_keys, by)

    def _preset_of(self, what, side, spec, style, start):
        """(keys, by, given, times) of one preset, or None."""
        if spec is None or spec is False:
            return None
        follow = None
        if isinstance(spec, dict) and "follow" in spec:
            spec = dict(spec)
            follow = spec.pop("follow")
        keys, by, given = _motion.preset(side, spec, what, base_tracking=style["tracking"])
        times = None
        if follow is not None:
            if side != "enter" or given["kind"] not in ("words", "letters"):
                raise ProgramError(f"{what}: follow= goes with enter=\"words\", to bring each word in as it is said")
            said = self._said(follow, cut_off=True)
            if said is not None:  # else they come in one after the other, on their own
                times = [_r(t - start, 4) for _, t, _ in said]
                keys.pop("reveal", None)
                by = "words"
        return keys, by, given, times

    def _built_motion(self, what, presets, own, hand_keys, by):
        out = {"keys": {}}
        times = None
        for side in ("enter", "exit"):
            got = presets.get(side)
            if not got:
                continue
            keys, pby, given, ptimes = got
            for prop, ks in keys.items():
                out["keys"][prop] = (out["keys"].get(prop) or []) + ks
            if pby:
                out["by"] = pby
            if ptimes is not None:
                times = ptimes
            out[side] = given
        out["keys"].update(own)
        for prop, ks in hand_keys.items():
            if ks:
                out["keys"][prop] = ks
            else:
                out["keys"].pop(prop, None)
        if by is not None:
            out["by"] = by
        if times is not None:
            out["times"] = times
        # With every key taken out by hand, a way in or out that was chosen is still shown as chosen.
        if not out["keys"] and not times and not (out.get("enter") or out.get("exit")):
            return None
        try:
            checked = _motion.check(out, what)
        except _motion.MotionError as exc:
            raise ProgramError(str(exc)) from None
        checked["own"] = own
        return checked

    # ---- graphic elements ---------------------------------------------------------------

    def _graphic(self, id, type_, settings, *, over=None, at=None, dur=None, look=None, font=None, color=None,
                 enter=None, exit=None, motion=None, fade=None, label=None, words=None, text_style=None):
        """A drawn element above everything, across `over` or at `at` for `dur`, with its settings checked."""
        line = _caller_line()
        ov = self._claim(id, line)
        what = f"'{id}'"
        edited = []
        if over is not None:
            if at is not None or dur is not None:
                raise ProgramError(f"{what}: give either over= or at= with dur=, not both")
            items = _items_of(over, f"{what} over")
            sf, ef = self._span(items)
            over_ids = [i.id for i in items]
            role = "graphic_over"
        else:
            if at is None or dur is None:
                raise ProgramError(f"{what} needs over= (an item or list of items) or both at= and dur=")
            start = _num(at, f"{what} at", minimum=0.0)
            d0 = _num(dur, f"{what} dur", minimum=0.0)
            sf = self._fr(start)
            if "dur_delta" in ov:
                dd = _ov_num(ov, "dur_delta")
                if dd:
                    d0 = _bmax(1.0 / self._F, d0 + dd)
                    edited.append("dur_delta")
            if "shift" in ov:
                sf = _bmax(0, self._fr(start + _ov_num(ov, "shift")))
                edited.append("shift")
            ef = sf + self._fr(d0)
            over_ids = []
            role = "graphic_at"
        self._check_keys(id, ov, role)
        if fade is not None:
            fade = _num(fade, f"{what} fade", minimum=0.0, maximum=10.0)
        given_fade = fade
        if "fade" in ov and isinstance(ov["fade"], (int, float)) and not isinstance(ov["fade"], bool):
            fade = _bmin(_bmax(float(ov["fade"]), 0.0), TEXT_FADE_MAX)
            edited.append("fade")
        try:
            el, warns = _elements.element_of(type_, settings, ov.get("element"), what=what)
        except _elements.ElementError as exc:
            raise ProgramError(str(exc)) from None
        self._warnings.extend(warns)
        if ov.get("element"):
            edited.append("element")
        base_center = list(_elements.center(el))
        position = None
        if isinstance(ov.get("position"), (list, tuple)) and len(ov["position"]) == 2 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) for v in ov["position"]):
            position = [_bmin(_bmax(float(v), -0.5), 1.5) for v in ov["position"]]
            edited.append("position")
        mult = 1.0
        if isinstance(ov.get("size"), (int, float)) and not isinstance(ov["size"], bool) and math.isfinite(ov["size"]):
            mult = _r(_bmin(_bmax(float(ov["size"]), 0.1), 10.0), 4)
            edited.append("size")
        el = _elements.placed(el, position, mult)
        style = None
        if type_ in _elements.WORDED:
            given = dict(text_style or {})
            if color is not None:
                given.setdefault("fill", _color(color, f"{what} color"))
            if font is not None:
                given["font"] = font
            look_, style, _align = self._text_look(id, ov, look, given, "left", edited)
        if ef - sf < 1:
            self._warnings.append(f"{what} is shown for less than a frame")
        d = {"id": id, "label": label or _elements.name_of(el), "kind": "graphic", "track": "text",
             "element": el, "draw": "doodla", "start": self._sec(sf), "duration": self._sec(_bmax(0, ef - sf)),
             "over": over_ids, "fade_in": 0.0, "fade_out": 0.0, "size": mult, "position": base_center,
             "placed": position, "_fade": fade, "_at": at, "_sf": sf, "_nf": _bmax(0, ef - sf), "edited": edited,
             "base": {"element": type_, "fade": given_fade, "center": base_center}, "line": line, "ov": ov}
        if style is not None:
            d["look_style"] = style
            d["look"] = look_
            # The size of its words, in output pixels, against the short side.
            d["font_size"] = int(round(_bmin(self._w, self._h) * {"lower_third": 0.06, "counter": 0.12, "captions": 0.062}[type_] * mult))
        motion_style = style or {"tracking": 0}
        if type_ == "counter" and not (isinstance(motion, dict) and "progress" in motion):
            # It counts unless told how: a way in or keyframes changed by hand go on top of that.
            motion = {**(motion or {}), "progress": [(0.0, 0.0, "linear"), (_bmin(1.5, (ef - sf) / self._F * 0.8), 1.0, "out")]}
        if type_ == "arrow" and enter is None and motion is None:
            enter = {"kind": "draw", "dur": 0.6}
        d["motion"] = self._item_motion(id, ov, enter, exit, motion, motion_style, self._sec(sf), edited)
        self._items["text"].append(d)
        self._decl.append(d)
        return Item(d)

    def shape(self, id, shape="rect", *, box=None, fill=None, stroke=None, radius=None, sides=None, hand=None,
              glow=None, shadow=None, **when):
        """A rectangle, rounded rectangle, ellipse, polygon, star or line in `box` (x, y, width, height)."""
        settings = _given(shape=shape, box=box, fill=fill, stroke=stroke, radius=radius, sides=sides, hand=hand,
                          glow=glow, shadow=shadow)
        if fill is False:
            settings["fill"] = None
        return self._graphic(id, "shape", settings, **when)

    def arrow(self, id, start, end, *, bend=None, color=None, width=None, head=None, tail=None, hand=None,
              glow=None, shadow=None, **when):
        """An arrow from `start` to `end` (x, y fractions of the frame), curved by `bend`; it draws itself on."""
        return self._graphic(id, "arrow", _given(start=start, end=end, bend=bend, color=color, width=width, head=head,
                                                 tail=tail, hand=hand, glow=glow, shadow=shadow), **when)

    def callout(self, id, kind="circle", *, box, color=None, width=None, hand=None, dim=None, glow=None, **when):
        """Something in the picture pointed out: a circle round it, a highlight, an underline, brackets or a spotlight."""
        return self._graphic(id, "callout", _given(kind=kind, box=box, color=color, width=width, hand=hand, dim=dim,
                                                   glow=glow), **when)

    def lower_third(self, id, name, role="", *, box=None, accent=None, panel=None, panel_opacity=None, side=None,
                    look=None, font=None, color=None, style=None, **when):
        """A name and what they do, on a bar in the lower part of the frame."""
        return self._graphic(id, "lower_third", _given(name=name, role=role, box=box, accent=accent, side=side,
                                                       panel=panel, panel_opacity=panel_opacity),
                             look=look, font=font, color=color, text_style=style, **when)

    def icon(self, id, name="check", *, box=None, svg=None, color=None, glow=None, shadow=None, **when):
        """A simple icon by name, or a logo or icon from the text of an SVG file, fitted into `box`."""
        return self._graphic(id, "icon", _given(name=name, box=box, svg=svg, color=color, glow=glow, shadow=shadow), **when)

    def counter(self, id, start=0, end=100, *, place=None, decimals=None, prefix=None, suffix=None, separator=None,
                look=None, font=None, color=None, style=None, **when):
        """A number that counts from `start` to `end` (over its first 1.5 s unless motion= says otherwise)."""
        return self._graphic(id, "counter", _given(start=start, end=end, decimals=decimals, prefix=prefix,
                                                   suffix=suffix, separator=separator, at=place),
                             look=look, font=font, color=color, text_style=style, **when)

    def progress_bar(self, id, *, box=None, value=None, color=None, track=None, track_opacity=None, radius=None,
                     steps=None, **when):
        """A bar that fills (keyframe its progress, or set value=); steps= makes it dots, one per step."""
        return self._graphic(id, "progress", _given(box=box, value=value, color=color, track=track,
                                                    track_opacity=track_opacity, radius=radius, steps=steps), **when)

    def drawing(self, id, source, *, box=None, props=None, moving=None, rate=None, glow=None, shadow=None, **when):
        """A doodla program of your own (as stimma.draw takes), drawn into `box`; with moving=True it is drawn
        again `rate` times a second, its t the seconds since it began."""
        return self._graphic(id, "program", _given(source=source, box=box, props=props, moving=moving, rate=rate,
                                                   glow=glow, shadow=shadow), **when)

    def captions(self, id, line, *, place=None, group=None, mode=None, accent=None, look=None, font=None, color=None,
                 style=None, label=None, **when):
        """What a voice says, a few words at a time, the word being said picked out as it is said."""
        if not isinstance(line, Item) or line._d.get("kind") != "audio":
            raise ProgramError(f"'{id}': captions follow a voice line (what p.audio returned)")
        words = self._said(line) if self._knows_words(line, "its captions are left out") else []
        start = float(line._d["start"])
        dur = float(line._d["duration"])
        settings = _given(words=[w for w, _, _ in words], times=[_r(t - start, 4) for _, t, _ in words], group=group,
                          mode=mode, accent=accent, at=place)
        when.setdefault("at", start)
        when.setdefault("dur", dur)
        item = self._graphic(id, "captions", settings, look=look or CAPTION_LOOK, font=font, color=color,
                             text_style=style, label=label or "Captions", **when)
        # They go with the voice: wherever the line ends up once the shots are laid out, with any hand nudge kept.
        d, a = item._d, line._d
        d["_voice"] = (a["id"], d["_sf"] - a["_sf"], d["_nf"] - a["_nf"])
        d["voice"] = a["id"]
        return item

    def template(self, id, name, /, *, over=None, at=None, dur=None, without=(), **params):
        """An opening title, lower third, quote, chapter title or end screen, made of parts you (and the person)
        can change.

        Returns its parts by name (``parts["title"]`` ...); each is an ordinary item with the id
        ``<id>-<part>``. ``without`` names parts to leave out.
        """
        what = f"'{id}'"
        try:
            given = _templates.params_of(name, params, what)
        except _templates.TemplateError as exc:
            raise ProgramError(str(exc)) from None
        if isinstance(without, str):
            without = (without,)
        unknown = [w for w in without if w not in _templates.PARTS[name]] if isinstance(without, (list, tuple)) else [without]
        if unknown:
            raise ProgramError(f"{what}: without= takes part names of the {_templates.NAMES[name].lower()}: "
                               f"{', '.join(_templates.PARTS[name])}; got {unknown[0]!r}")
        when = {"over": over} if over is not None else {"at": at, "dur": dur}
        if over is None and (at is None or dur is None):
            raise ProgramError(f"{what} needs over= (an item or list of items) or both at= and dur=")
        return _templates.build(self, id, name, when, given, without)

    def word_times(self, voice):
        """(word, start, end) in the video's seconds for each word a voice says: when it is heard, where that is
        known, else spread over its speech by length. Empty when the words are not known at all."""
        return self._said(voice) or []

    def _knows_words(self, voice, otherwise):
        """Whether the words of a voice are known. When not, the video shows all the same, and says what it does without."""
        take = self.take(voice._d["slot"]) if voice._d.get("slot") else None
        if take is not None and (take.words or take.said):
            return True
        if take is not None and take.media_id not in self._unheard:
            self._unheard.append(take.media_id)
        note = f"the words of '{voice._d['id']}' are not known, so {otherwise}"
        if note not in self._warnings:
            self._warnings.append(note)
        return False

    def _said(self, voice, cut_off=False):
        """The words of ``word_times``; with ``cut_off``, those cut off with the ends of the voice too, at those ends.

        Those of a recording that are not known are taken to be the ones of another take of the line. None when
        there is no such take either."""
        if not isinstance(voice, Item):
            raise ProgramError(f"word_times needs a voice line (what p.audio returned), got {voice!r}")
        d = voice._d
        take = self.take(d["slot"]) if d.get("slot") else None
        said, heard = (take.said, take.words) if take is not None else (None, [])
        if d.get("kind") != "audio":
            raise ProgramError(f"'{d['id']}' is not a voice line, so it has no words to go by")
        if not self._knows_words(voice, "when each is said is a guess"):
            others = (Take(d["slot"], "audio", t) for t in self._slots[d["slot"]]["takes"]) if take is not None else ()
            said = next((t.said or " ".join(w for w, _, _ in t.words) for t in others if t.said or t.words), None)
            if not said:
                return None
        start, dur = float(d["start"]), float(d["duration"])
        src_in = float(d.get("src_in") or 0.0)
        if heard:
            inside = [(w, start + a - src_in, start + b - src_in) for w, a, b in heard]
            return [(w, _r(_bmin(_bmax(a, start), start + dur), 4), _r(_bmin(_bmax(b, start), start + dur), 4))
                    for w, a, b in inside if cut_off or (b > start and a < start + dur)]
        heard = take.heard or (src_in, src_in + dur)
        a = _bmax(start, start + heard[0] - src_in)
        b = _bmin(start + dur, start + heard[1] - src_in)
        if b <= a:
            a, b = start, start + dur
        words = said.split()
        weights = [len(w.strip(".,!?;:")) + 1.5 for w in words]
        total = sum(weights) or 1.0
        out, t = [], a
        for w, k in zip(words, weights):
            step = (b - a) * k / total
            out.append((w, _r(t, 4), _r(t + step, 4)))
            t += step
        return out

    def move(self, item, *, by=None, **keys):
        """Add keyframes to a drawn item after it was declared: p.move(title, scale=p.pulse(beats, of=title))."""
        if not isinstance(item, Item) or item._d.get("draw") != "doodla":
            raise ProgramError("move needs a text or graphic (what p.text or a graphic call returned)")
        d = item._d
        what = f"'{d['id']}'"
        m = d.get("motion") or {"keys": {}}
        hand = d["ov"].get("motion") if isinstance(d["ov"].get("motion"), dict) else {}
        hand_keys = (hand or {}).get("keys") or {}
        try:
            for prop, ks in keys.items():
                checked = _motion.check_keys(prop, ks, what)
                m["keys"][prop] = checked if prop not in hand_keys else m["keys"].get(prop, [])
                m.setdefault("own", {})[prop] = checked
            if by is not None:
                m["by"] = by
            own = m.pop("own", {})
            m = _motion.check(m, what)
            m["own"] = own
        except _motion.MotionError as exc:
            raise ProgramError(str(exc)) from None
        d["motion"] = m
        return item

    def pulse(self, times, *, of, amount=1.08, length=0.25, prop="scale"):
        """Keyframes that kick `prop` of item `of` up by `amount` at each of `times` (video seconds), e.g. on the beats."""
        if not isinstance(of, Item):
            raise ProgramError("pulse needs of= the item it moves (what p.text returned)")
        start = float(of._d["start"])
        end = start + float(of._d["duration"])
        rest = _motion.DEFAULTS.get(prop, 0.0)
        keys = []
        for t in sorted(float(x) for x in times):
            if t < start or t >= end:
                continue
            rel = t - start
            keys += [[_r(rel, 4), rest * amount if prop == "scale" else rest + amount, "snappy"],
                     [_r(rel + length, 4), rest, "smooth"]]
        return keys[: _motion.MAX_KEYS]

    def _text_look(self, id, ov, look, given, align, edited, old_way=False):
        """(look, style, align) of the words: the look, the program's settings, then the hand's."""
        what = f"'{id}'"
        name = _looks.look_name(look) or _looks.DEFAULT_LOOK
        if ov.get("look") is not None:
            if _looks.look_name(ov["look"]):
                name = _looks.look_name(ov["look"])
                edited.append("look")
            else:
                self._warnings.append(f"{what}: the hand-set look is unknown and was set aside")
        hand = {}
        if ov.get("color") is not None:
            try:
                hand["fill"] = _color(ov["color"], f"{what} color")
            except ProgramError:
                self._warnings.append(f"{what}: the hand-set color is not a color and was set aside")
        if ov.get("font") is not None:
            hand["font"] = ov["font"]
        if isinstance(ov.get("style"), dict):
            hand.update(ov["style"])
        elif ov.get("style") is not None:
            self._warnings.append(f"{what}: the hand-set style is not a set of settings and was set aside")
        # A look picked by hand starts over from that look: what the program set is put aside. One of the
        # old looks, picked on words drawn the old way, kept their font and color.
        if "look" in edited:
            old = old_way and ov["look"] in TEXT_LOOKS
            given = {k: given[k] for k in ("font", "fill") if k in given} if old else {}
        try:
            style, warnings = _looks.style_of(name, given, hand, what=what)
        except _looks.StyleError as exc:
            raise ProgramError(str(exc)) from None
        self._warnings.extend(warnings)
        if hand and len(warnings) < len(hand):
            edited.append("style")
        if align is None:
            align = _looks.LOOK_ALIGN.get(name, "center")
        return name, style, align

    def audio(self, id, slot, *, at, src=None, gain_db=0.0, fade_in=0.0, fade_out=0.0, envelope=(), label=None, level=None):
        """A stretch of sound placed at `at` on the timeline.

        `envelope` is a list of (time on the timeline, change in dB) points, linear between them.
        """
        line = _caller_line()
        ov = self._claim(id, line)
        self._check_keys(id, ov, "audio")
        slot = self._own_slot(ov, slot)
        take = self.take(slot)
        if take.kind == "still" or (take.kind == "clip" and not take.has_audio):
            raise ProgramError(f"'{id}': take '{take.id}' of slot '{slot}' has no sound")
        if take.duration is None or take.duration <= 0:
            raise ProgramError(f"take '{take.id}' of slot '{slot}' has no known length")
        at = asked = _num(at, f"'{id}' at", minimum=0.0)
        if src is None:
            a, b = 0.0, take.duration
        else:
            if not isinstance(src, (tuple, list)) or len(src) != 2:
                raise ProgramError(f"'{id}': src must be (start, end) in seconds of the take, got {src!r}")
            a = _bmax(0.0, _num(src[0], f"'{id}' src start"))
            b = _bmin(take.duration, _num(src[1], f"'{id}' src end"))
        gain_db = self._gain(id, take, level, _num(gain_db, f"'{id}' gain_db", minimum=-120.0, maximum=24.0))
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
        base = {"src_in": _r(a), "src_out": _r(b), "gain_db": _r(gain_db, 2), "duration": _r(_bmax(0.0, b - a)),
                "fade_in": _r(fade_in), "fade_out": _r(fade_out)}
        edited = []
        if self._trims_apply(id, ov, take, ("in_delta", "out_delta")):
            di = _ov_num(ov, "in_delta") if "in_delta" in ov else 0.0
            do = _ov_num(ov, "out_delta") if "out_delta" in ov else 0.0
            if di or do:
                split_take, split_out = self._split_out.get(id, (None, 0.0))
                if split_take == take.id:
                    b = split_out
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
        for key in ("fade_in", "fade_out"):
            if key in ov and ov[key] is not None:
                v = _bmax(_ov_num(ov, key), 0.0)
                if key == "fade_in":
                    fade_in = v
                else:
                    fade_out = v
                edited.append(key)
        if "shift" in ov:
            at = _bmax(0.0, at + _ov_num(ov, "shift"))
            edited.append("shift")
        # The start goes on the frame grid; the source moves with it so the sound stays in place.
        sf = self._fr(at)
        a2 = a + (sf / self._F - at)
        if a2 < 0:
            sf += 1
            a2 += 1.0 / self._F
        a = _bmin(a2, b)
        nf = int(math.floor((b - a) * self._F + 1e-3))
        length = nf / self._F
        if length < 0.01:
            self._warnings.append(f"'{id}' has no sound left in its window and is silent")
        d = {"id": id, "label": label or _id_label(id), "kind": "audio", "track": "audio", "slot": slot, "take": take.id,
             "media_id": take.media_id, "media_hash": take.media_hash,
             "start": self._sec(sf), "duration": self._sec(nf), "src_in": _r(a, 6), "src_out": _r(a + length, 6),
             "gain_db": _r(gain_db, 2), "fade_in": _r(_bmin(fade_in, length)),
             "fade_out": _r(_bmin(fade_out, length)), "envelope": env, "_fades": (fade_in, fade_out),
             "media_duration": take.duration, "edited": edited, "base": base, "line": line, "ov": ov,
             "_at": asked, "_sf": sf, "_nf": nf}
        if ov.get("mute") is True:
            d["mute"] = True
            edited.append("mute")
        self._items["audio"].append(d)
        self._decl.append(d)
        return Item(d)

    def music(self, id, slot, *, level=-20.0, under=-30.0, quiet_over=(), at=0.0, until=None, fade_in=0.5, fade_out=1.5,
              label=None, loop_beats=None):
        """Music from `at` to `until`, or to the end of the video: repeated when it is too short, and lower under voices.

        `level` and `under` are LUFS, alone and under a voice; `quiet_over` are shots in which somebody speaks.
        """
        line = _caller_line()
        ov = self._claim(id, line)
        slot = self._own_slot(ov, slot)
        take = self.take(slot)
        if take.kind == "still" or (take.kind == "clip" and not take.has_audio) or not take.duration:
            raise ProgramError(f"'{id}': take '{take.id}' of slot '{slot}' has no sound")
        shots = _items_of(quiet_over, f"'{id}' quiet_over") if quiet_over else []
        self._music.append({
            "id": id, "slot": slot, "line": line, "label": label or _id_label(id), "hidden": ov.get("hidden") is True,
            "cycle": music_cycle(take, loop_beats, self._rules), "loop_beats": loop_beats,
            "level": _num(level, f"'{id}' level", minimum=-70.0, maximum=0.0),
            "under": _num(under, f"'{id}' under", minimum=-70.0, maximum=0.0),
            "over": [i.id for i in shots], "at": self._moment(at, f"'{id}' at"),
            "until": None if until is None else self._moment(until, f"'{id}' until"),
            "fade_in": _num(fade_in, f"'{id}' fade_in", minimum=0.0),
            "fade_out": _num(fade_out, f"'{id}' fade_out", minimum=0.0),
        })

    def _moment(self, value, what):
        """A time in the video, or the item whose start it is: that one is looked up once everything has its place."""
        return value.id if isinstance(value, Item) else _num(value, what, minimum=0.0)

    def _lay_music(self, frames):
        """Put the music under the finished video."""
        starts = {i["id"]: i["start"] for t in ("V1", "V2", "text", "audio") for i in self._items[t]}
        for m in self._music:
            end = frames / self._F
            m = {**m, "at": starts.get(m["at"], 0.0) if isinstance(m["at"], str) else m["at"]}
            until = starts.get(m["until"], end) if isinstance(m["until"], str) else m["until"]
            if until is not None:
                end = _bmin(end, until + MUSIC_LAP)  # under the start of what follows it
            if m["hidden"] or m["at"] >= end:
                continue
            take = self.take(m["slot"])
            a, b = take.heard or (0.0, take.duration)
            spoken = [(i["start"], i["start"] + i["duration"]) for i in self._items["audio"]
                      if i["duration"] >= 0.6 and i["slot"] != m["slot"] and not i.get("_music") and not i.get("mute")
                      and not self.take(i["slot"]).effect]
            spoken += [(i["start"], i["start"] + i["duration"]) for i in self._items["V1"] if i["id"] in m["over"]]
            env = _dips(spoken, _bmin(0.0, m["under"] - m["level"]))
            cycle = m["cycle"]
            step, lap = cycle.period, cycle.crossfade
            aligned = cycle.loop_beats is not None
            span = b - a
            if aligned and (m["loop_beats"] is not None or end - m["at"] > span):
                span = cycle.intro + step + lap
            if m["loop_beats"] is not None and not aligned:
                self._warnings.append(f"'{m['id']}': no room for {m['loop_beats']} measured beats and a crossfade. "
                                      "Using the recording with timed crossfades instead.")
            t, n = m["at"], 1
            pieces = []
            while t < end - 0.05 and n <= 60:
                length = span if n == 1 else span - cycle.intro
                pieces.append((t, _bmin(length, end - t)))
                if t + length >= end - (1e-6 if aligned else 0.05):
                    break
                if aligned and n == 60:
                    raise ProgramError(f"'{m['id']}' needs more than 60 passes. Choose a longer phrase or recording.", m["line"])
                t, n = (m["at"] + cycle.intro + n * step if aligned else t + step), n + 1
            # A second of the song again at the very end is worse than a second of quiet, and a short
            # stretch of it than an earlier change-over.
            if not aligned and len(pieces) > 1 and pieces[-1][1] < MUSIC_LEAST:
                before, length = pieces[-2][0], pieces[-1][1]
                if end - (before + pieces[-2][1]) <= 1.5:
                    pieces.pop()
                elif pieces[-2][1] > 2 * MUSIC_LEAST:
                    more = MUSIC_LEAST - length
                    pieces[-2] = (before, pieces[-2][1] - more)
                    pieces[-1] = (pieces[-1][0] - more, MUSIC_LEAST)
            if len(pieces) > 1 and (self._rules >= 7 or m["loop_beats"] is not None):
                if self._beat_grids.get((m["slot"], m["at"]), step) != step:
                    self._warnings.append(f"'{m['id']}': use the same loop_beats in p.beats and p.music to keep cuts aligned")
                if not aligned and m["loop_beats"] is None:
                    self._warnings.append(f"'{m['id']}': the music repeats with timed crossfades. "
                                          "No steady group of four beats was available for alignment.")
                if aligned:
                    self._music_loops.append({"id": m["id"], "beats": cycle.loop_beats, "period": _r(step, 6),
                                              "crossfade": _r(lap), "passes": len(pieces)})
            for n, (t, length) in enumerate(pieces):
                first, last = n == 0, n == len(pieces) - 1
                name = m["id"] if first else f"{m['id']}~{n + 1}"
                if first:
                    del self._ids[name]
                source = a if first else a + cycle.intro
                self.audio(name, m["slot"], at=t, src=(source, source + length), level=m["level"], envelope=[p for p in env if p[0] >= 0],
                           fade_in=m["fade_in"] if first else lap, fade_out=m["fade_out"] if last else lap,
                           label=m["label"])
                self._ids[name] = self._items["audio"][-1]["line"] = m["line"]
                d = self._items["audio"][-1]
                d["_music"] = True
                if d["ov"].get("hidden") is True:
                    self._items["audio"].pop()

    def _duck(self):
        """Sounds the person set to go down while somebody speaks: under voice lines, and shots that are loud themselves."""
        for d in self._items["audio"]:
            down = _ov_num(d["ov"], "duck")
            if not down:
                if d["ov"].get("duck") is not None and d["envelope"]:
                    d["envelope"] = []  # turned off by hand
                    d["edited"].append("duck")
                continue
            spoken = [(i["start"], i["start"] + i["duration"]) for i in self._items["audio"]
                      if i is not d and i["slot"] != d["slot"] and i["duration"] >= 0.6 and not i.get("_music") and not i.get("mute") and not self.take(i["slot"]).effect
                      and not _ov_num(i["ov"], "duck") and (i.get("media_duration") or 0) < 20]
            for i in self._items["V1"]:
                if i["kind"] != "clip" or i.get("mute") or i["hold"] or not i.get("has_audio"):
                    continue
                lufs = self.take(i["slot"]).lufs
                if lufs is not None and lufs + (i.get("volume_db") or 0.0) > SPEAKING:
                    spoken.append((i["start"], i["start"] + i["duration"] - (i.get("freeze") or 0.0)))
            d["envelope"] = [{"t": _r(t), "db": _r(db, 2)} for t, db in _dips(spoken, _bmax(-40.0, _bmin(down, 0.0))) if t >= 0]
            d["edited"].append("duck")

    def fade_out(self, seconds=1.0):
        """Fade the picture and the sound out at the end of the video."""
        self._end_fade = _num(seconds, "p.fade_out", minimum=0.0, maximum=END_FADE_MAX)

    def _ending(self):
        """The fade at the end: the last shot dips to black and nothing after it comes up again."""
        hand = self._values.get(END_FADE)
        fade = self._end_fade
        if not isinstance(hand, bool) and isinstance(hand, (int, float)) and math.isfinite(hand):
            fade = _bmin(_bmax(float(hand), 0.0), END_FADE_MAX)
        self._end_fade = _r(fade)
        shown = self._items["V1"]
        if fade <= 0 or not shown:
            return
        last = shown[-1]
        f = _bmin(self._fr(fade), int(0.9 * last["_nf"]))
        if f < 1:
            return
        last["out"] = {"kind": "dip", "duration": self._sec(f), "color": "#000000"}
        end = last["_sf"] + last["_nf"]
        for a in self._items["audio"]:
            if a["_sf"] + a["_nf"] >= end - 1:
                a["_fades"] = (a["_fades"][0], _bmax(a["_fades"][1], f / self._F))
                a["fade_out"] = _r(_bmin(a["_fades"][1], a["duration"]))

    def _follow_voices(self):
        """Captions start and end with the voice line they show, where it ended up."""
        lines = {a["id"]: a for a in self._items["audio"]}
        for d in self._items["text"]:
            voice = d.get("_voice")
            a = lines.get(voice[0]) if voice else None
            if a is None:
                continue
            sf = _bmax(0, a["_sf"] + voice[1])
            nf = _bmax(1, a["_nf"] + voice[2])
            d["_sf"], d["_nf"] = sf, nf
            d["start"], d["duration"] = self._sec(sf), self._sec(nf)

    def _heard_in(self, d):
        """(word, start, end) in the video's seconds for each word heard in a voice or a shot, where it ended up;
        None when nobody has listened to it yet."""
        take = self.take(d["slot"])
        if take.effect or take.quiet or d.get("hold") or not (take.kind == "audio" or take.has_audio):
            return []
        heard = take.words or take.heard_since
        start, src_in, speed = d["_sf"] / self._F, float(d["src_in"]), float(d.get("speed") or 1.0)
        length = _bmin(float(d["duration"]), (float(d["src_out"]) - src_in) / speed)
        if not heard:
            if take.media_id not in self._unheard:
                self._unheard.append(take.media_id)
            # Until then, what a voice was made to say, spread over its speech.
            return self._said(Item(d)) if d["kind"] == "audio" and take.said else None
        placed = ((w, start + (a - src_in) / speed, start + (b - src_in) / speed) for w, a, b in heard)
        return [(w, _bmax(a, start), _bmin(b, start + length)) for w, a, b in placed if b > start and a < start + length]

    def _place_captions(self):
        """Captions put in by hand are shown while there are words in their voice, wherever it is by now.
        What nobody speaks in, or is gone, has none."""
        voices = {i["id"]: i for t in ("V1", "V2", "audio") for i in self._items[t]}
        kept, mine = [], []
        for d in self._items["text"]:
            if "_says" not in d:
                kept.append(d)
                continue
            voice = voices.get(d["voice"])
            words = self._heard_in(voice) if voice else []
            if words == []:
                continue
            if words is None:
                sf, ef = voice["_sf"], voice["_sf"] + voice["_nf"]
            else:
                sf = _bmax(voice["_sf"], int(math.ceil((words[0][1] - 1e-6) * self._F)))
                ef = _bmin(voice["_sf"] + voice["_nf"], self._fr(words[-1][2] + CAPTION_REST))
            d["_says"] = words or []
            d["_sf"], d["_nf"] = sf, _bmax(1, ef - sf)
            mine.append(d)
        mine.sort(key=lambda d: d["_sf"])
        for d, nxt in zip(mine, mine[1:]):
            # One's last words do not stay past the start of the next one's.
            if d["_says"] and d["_sf"] < nxt["_sf"] < d["_sf"] + d["_nf"]:
                d["_nf"] = _bmax(nxt["_sf"], int(math.ceil(d["_says"][-1][2] * self._F - 1e-6))) - d["_sf"]
        self._stack_captions(kept, mine)
        end = _bmax([self._cursor] + [d["_sf"] + d["_nf"] for d in kept + self._items["V2"]])
        for d in mine:
            d["_nf"] = _bmin(d["_nf"], end - d["_sf"])
            d["start"], d["duration"] = self._sec(d["_sf"]), self._sec(d["_nf"])
        self._items["text"] = kept + [d for d in mine if d["_nf"] > 0]

    def _stack_captions(self, kept, mine):
        """While two speak at once, the captions of the one who began later are above the other's, unless they
        were put somewhere by hand."""
        usual = list(_elements.TYPES["captions"]["at"][0])

        def half(d):
            """Half the height of the tallest group, its box and a gap included, as a fraction of the frame's. The
            letters are taken to be as wide as the widest font of their kind: rather a gap than one over the other."""
            el, size, style = d["element"], d["font_size"], d["look_style"]
            words = [w for w, _, _ in d["_says"]] if d.get("_says") else el["words"]
            condensed = _looks.FONTS.get(style["font"], ("",))[0] == "condensed"
            wide = (0.51 if condensed else 0.72 if style["caps"] else 0.61) + style["tracking"] / 1000
            fits = _bmax(size, style["wrap"] * self._w) / (wide * size)
            most = 1
            for i in range(0, len(words), el["group"]):
                lines, used = 1, 0
                for w in words[i:i + el["group"]]:
                    if used and used + 1 + len(w) > fits:
                        lines, used = lines + 1, len(w)
                    else:
                        used += len(w) + (1 if used else 0)
                most = _bmax(most, lines)
            pad = 0.45 * style["box"]["padding"] if style.get("box") else 0.0
            return (0.6 * most * _bmax(style["line_height"], 1.2) + pad + 0.1) * size / self._h

        taken = []
        for d in [k for k in kept if k["kind"] == "graphic" and k["element"]["type"] == "captions"] + mine:
            if d["placed"] is not None or d["element"]["at"] != usual:
                continue
            sf, ef, tall = d["_sf"], d["_sf"] + d["_nf"], half(d)
            y = usual[1]
            # Those the program made stay where it put them.
            for a, b, there, room in sorted(taken, key=lambda t: -t[2]) if "_says" in d else ():
                if a < ef and sf < b and y - tall < there + room and there - room < y + tall:
                    y = there - room - tall
            taken.append((sf, ef, y, tall))
            if y != usual[1]:
                d["element"]["at"] = [usual[0], _r(y, 5)]
                d["position"] = d["base"]["center"] = list(d["element"]["at"])

    def _say_captions(self):
        """The words of captions put in by hand, from where they start on the screen."""
        for d in self._items["text"]:
            if d.get("_says"):
                # Finely enough that a word that starts with a frame is picked out in that frame.
                start = d["_sf"] / self._F
                d["element"].update(words=[w[:60] for w, _, _ in d["_says"]], times=[_r(a - start, 7) for _, a, _ in d["_says"]],
                                    ends=[_r(b - start, 7) for _, _, b in d["_says"]])

    def _time_text(self):
        """Give words the time on screen they were given by hand, within the video."""
        for d in self._items["text"]:
            di, do = _ov_num(d["ov"], "in_delta"), _ov_num(d["ov"], "out_delta")
            sf, ef = d["_sf"], d["_sf"] + d["_nf"]
            if self._rules >= 2 and d.get("over"):
                # Over a dissolve the words of one shot leave in its first half, the next one's come in the second.
                for edge, m, nxt in self._text_joins(d):
                    f = m["_trf"] if m["transition"]["kind"] in ("dissolve", "wipe") else 0
                    if edge == "in":
                        sf += f // 2
                    else:
                        ef -= f - f // 2
            if di or do:
                least = _bmax(1, self._fr(MIN_TEXT))
                sf = _bmin(_bmax(sf + self._fr(di), 0), _bmax(0, self._cursor - least))
                ef = _bmin(_bmax(ef + self._fr(do), sf + least), _bmax(self._cursor, sf + least))
                for key, v in (("in_delta", di), ("out_delta", do)):
                    if v:
                        d["edited"].append(key)
            if ef <= sf:
                continue
            d["_sf"], d["_nf"] = sf, ef - sf
            d["start"], d["duration"] = self._sec(sf), self._sec(ef - sf)

    def _time_layers(self):
        """Give pictures on top the time on screen they were given by hand, within the video."""
        starts = {m["id"]: m["_sf"] for m in self._items["V1"]}
        for d in self._items["V2"]:
            di, do = _ov_num(d["ov"], "from_delta"), _ov_num(d["ov"], "to_delta")
            if not di and not do:
                continue
            least = _bmax(1, self._fr(MIN_TEXT))
            sf = _bmin(_bmax(d["_sf"] + self._fr(di), 0), _bmax(0, self._cursor - least))
            ef = _bmin(_bmax(d["_sf"] + d["_nf"] + self._fr(do), sf + least), _bmax(self._cursor, sf + least))
            d["edited"] += [k for k, v in (("from_delta", di), ("to_delta", do)) if v]
            if sf != starts.get(d.get("follows"), sf):
                d["follows"] = None  # it no longer comes in with a shot, nor by its transition
            d["_sf"], d["start"] = sf, self._sec(sf)
            self._fit_layer(d, ef - sf)

    def _text_joins(self, d):
        """The transitions at the two ends of what a text is shown over: ("in", shot, None), ("out", next shot, shot)."""
        shown = self._items["V1"]
        pos = {m["id"]: n for n, m in enumerate(shown)}
        mains = [pos[i] for i in d.get("_on", d["over"]) if i in pos]
        if not mains:
            return
        yield "in", shown[_bmin(mains)], None
        if _bmax(mains) + 1 < len(shown):
            yield "out", shown[_bmax(mains) + 1], shown[_bmax(mains)]

    # ---- hand order and removal ---------------------------------------------------------

    def _sequence(self, main):
        """The main track in the order the person set by hand (the program's order without one)."""
        by_id = {m["id"]: m for m in main}
        prog = self._natural_order(main)
        order = self._hand_order
        if order is None:
            return [by_id[i] for i in prog]
        if not isinstance(order, (list, tuple)) or not all(isinstance(i, str) for i in order):
            self._warnings.append("the hand order of the shots is not a list of item ids and was set aside")
            return [by_id[i] for i in prog]
        seq = []
        for i in order:
            if i in prog and i not in seq:
                seq.append(i)
        if not seq:
            return [by_id[i] for i in prog]
        # An item the hand order does not mention keeps its place after the item it follows
        # in the program (first when it follows none).
        for n, i in enumerate(prog):
            if i in seq:
                continue
            seq.insert(0 if n == 0 else seq.index(prog[n - 1]) + 1, i)
        return [by_id[i] for i in seq]

    def _natural_order(self, main):
        """The program's order, with each shot added by hand after the one it was put behind."""
        out = [m["id"] for m in main if m["id"] not in self._after]
        for i in (m["id"] for m in main if m["id"] in self._after):
            anchor = self._after[i]
            out.insert(0 if anchor is None else (out.index(anchor) + 1 if anchor in out else len(out)), i)
        return out

    def _add_by_hand(self):
        """Declare what the person added, once the program has run."""
        self._program_end = self._cursor
        # A piece of a split shot can be split again, so an item may lean on one added later.
        waiting = [(i, a) for i, a in self._added.items() if isinstance(a, dict) and i not in self._ids]
        items = {d["id"]: d for d in self._decl}
        while waiting:
            later = []
            for id, a in waiting:
                if a.get("kind") == "layer" and a.get("through") is True and any(b.get("kind") in ("shot", "card") for _, b in waiting):
                    later.append((id, a))  # over the whole video, whatever is still to come
                    continue
                lean = a.get("after") if a.get("kind") in ("shot", "card") else a.get("voice" if a.get("kind") == "captions" else "over")
                if isinstance(lean, str) and lean not in items and any(lean == j for j, _ in waiting if j != id):
                    later.append((id, a))
                    continue
                try:
                    self._add_one(id, a, items)
                except ProgramError as e:
                    self._warnings.append(f"'{id}' was added by hand but cannot be shown: {e}")
                    self._ids.setdefault(id, None)
                else:
                    if self._decl and self._decl[-1]["id"] == id:
                        items[id] = self._decl[-1]
                        items[id]["added"] = True
            if len(later) == len(waiting):
                later = [(i, {**a, "after": None}) for i, a in later if a.get("kind") in ("shot", "card") or (a.get("kind") == "layer" and a.get("through") is True)]
            waiting = later

    def _add_one(self, id, a, items):
        kind = a.get("kind")
        if kind in ("shot", "card"):
            src, dur = a.get("src"), a.get("dur")
            if kind == "card":
                self.card(id, dur=dur if dur is not None else ADDED_STILL, color=a.get("color") or "#000000",
                          label=a.get("label"))
            else:
                hold = a.get("hold") is True
                if dur is None and (hold or self.take(a.get("slot")).kind == "still"):
                    dur = ADDED_STILL
                self.shot(id, a.get("slot"), src=tuple(src) if isinstance(src, (list, tuple)) else None, dur=dur,
                          hold=hold, crop=a.get("crop"), box=a.get("box"), fit=a.get("fit") or "fill",
                          volume_db=_ov_num(a, "volume_db"), mute=a.get("mute") is True, label=a.get("label"))
            self._after[id] = a.get("after")
            piece = a.get("piece_of")
            if isinstance(piece, str) and piece in items:
                # Words and layers shown over the whole shot stay over both pieces.
                for d in self._decl:
                    if piece in (d.get("over") or []):
                        d["over"].append(id)
        elif kind == "layer":
            shots = [Item(d) for d in self._items["V1"] if a.get("through") is True or d["id"] == a.get("over")]
            if shots:  # else what it was shown over is gone, and so is it
                self.layer(id, a.get("slot"), over=shots, label=a.get("label"))
                if a.get("through") is True:
                    self._decl[-1]["through"] = True
        elif kind == "template":
            over = a.get("over")
            if over not in items or a.get("name") not in _templates.TEMPLATES:
                return
            params = a.get("params") if isinstance(a.get("params"), dict) else {}
            try:
                self.template(id, a["name"], over=Item(items[over]), **params)
            except ProgramError as exc:
                self._warnings.append(f"'{id}': {exc}")
        elif kind == "graphic":
            over = a.get("over")
            type_ = a.get("type")
            if over not in items or type_ not in _elements.TYPES or type_ == "captions":
                return  # what it was shown over is gone, and so is it
            settings = a.get("settings") if isinstance(a.get("settings"), dict) else {}
            try:
                self._graphic(id, type_, settings, over=Item(items[over]), label=a.get("label"), fade=a.get("fade"))
            except ProgramError as exc:
                self._warnings.append(f"'{id}': {exc}")
                self._ids.pop(id, None)
        elif kind == "captions":
            voice = items.get(a.get("voice"))
            if voice is None or voice["kind"] not in ("audio", "clip"):
                return  # the voice they show the words of is gone, and so are they
            self._graphic(id, "captions", {}, at=voice["start"], dur=voice["duration"], look=CAPTION_LOOK, label="Captions")
            self._decl[-1].update(_fixed=True, _says=None, voice=voice["id"])
        elif kind == "text":
            over = a.get("over")
            if over not in items:
                return  # what it was shown over is gone, and so is it
            self.text(id, a.get("text") if isinstance(a.get("text"), str) else "", over=Item(items[over]),
                      style=a.get("style") or "caption", label=a.get("label"), size=a.get("size"), fade=a.get("fade"))
        elif kind == "audio":
            at = _ov_num(a, "at")
            src = a.get("src")
            label = a.get("label")
            if not label:
                take = self.take(a.get("slot"))
                label = take.said or ("Music" if (take.duration or 0) >= 12 else "Sound")
            self.audio(id, a.get("slot"), at=_bmax(0.0, at), src=tuple(src) if isinstance(src, (list, tuple)) else None,
                       gain_db=_ov_num(a, "gain_db"), fade_in=_ov_num(a, "fade_in"), fade_out=_ov_num(a, "fade_out"),
                       label=label)
            self._decl[-1]["_fixed"] = True
            if isinstance(a.get("piece_of"), str) and a.get("anchor") is not None:
                self._decl[-1]["_piece"] = (a["piece_of"], _ov_num(a, "anchor"))
        else:
            raise ProgramError(f"it is of an unknown kind ({kind!r})")

    def _keep_with_shots(self, natural):
        """Sound and words written at a fixed time go along when the shots before them got longer or shorter.

        ``natural`` is the same program before any length was changed by hand. What the program places
        relative to a shot has moved already.
        """
        if natural is None:
            return
        was = {m["id"]: (m["_sf"], m["_sf"] + m["_nf"]) for m in natural._items["V1"]}
        now = {m["id"]: m for m in self._items["V1"]}
        end = natural._cursor
        placed = {d["id"]: d for t in ("text", "audio") for d in natural._items[t]}
        for d in self._items["text"] + self._items["audio"]:
            n = placed.get(d["id"])
            if n is None or d.get("over") or d["_at"] != n["_at"]:
                continue
            start, length = self._fr(n["_at"]), n["_nf"]
            if 2 * length >= end:
                continue  # what runs under much of the video belongs to no one shot
            home = next((i for i, (a, b) in was.items() if a <= start < b and i in now), None)
            # Over a dissolve two shots share the time: the later one is what the words are for.
            home = next((i for i, (a, b) in reversed(was.items()) if a <= start < b and i in now), home)
            if home is None or 2 * (was[home][1] - start) < length:
                continue
            offset = _bmin(start - was[home][0], _bmax(0, now[home]["_nf"] - self._fr(0.2)))
            shift = now[home]["_sf"] + offset - start
            if shift:
                d["_sf"] = _bmax(0, d["_sf"] + shift)
                d["start"] = self._sec(d["_sf"])
                for e in d.get("envelope") or []:
                    e["t"] = _r(e["t"] + shift / self._F)

    def _relayout(self):
        """Lay the main track out in its final order, then move what is tied to its items."""
        main = self._items["V1"]
        old = {m["id"]: (m["_sf"], m["_sf"] + m["_nf"]) for m in main}
        old_end = self._cursor if self._program_end is None else self._program_end
        # Sound and text placed in time move with the shot they lie in. A voice line may run on past its
        # shot's end: it goes with the shot it starts in. What runs under much of the video stays put.
        attach = {}
        for d in self._items["text"] + self._items["audio"]:
            if d.get("over") or d.get("_fixed"):
                continue
            s, e = d["_sf"], d["_sf"] + d["_nf"]
            if self._after and d["track"] == "audio" and s <= 1 and e >= old_end - 1:
                continue  # sound under the whole video belongs to no one shot
            best = None
            for m in main:
                if m["id"] in self._after:
                    continue
                ms, me = old[m["id"]]
                inside = e <= me or (self._rules >= 2 and d["track"] == "audio" and s < me and 2 * (e - s) < old_end)
                if self._rules >= 3 and d["track"] == "audio" and 2 * (_bmin(e, me) - _bmax(s, ms)) < e - s:
                    inside = False  # music in stretches runs on under the next shots: it is not this one's
                if ms <= s and inside and (best is None or ms > old[best][0]):
                    best = m["id"]
            attach[d["id"]] = best
        seq = self._sequence(main)
        shown = [m for m in seq if not m["_hidden"]]
        changed = [m["id"] for m in seq] != [m["id"] for m in main] or len(shown) != len(seq)
        cursor, prev = 0, None
        for m in main:
            m["out"] = None
        for m in shown:
            cursor = self._lay(m, prev, cursor, warn=True)
            prev = m
        self._cursor = cursor
        pos = {m["id"]: n for n, m in enumerate(shown)}
        gone = {m["id"] for m in main if m["_hidden"]}
        gone |= {d["id"] for d in self._decl if d["track"] != "V1" and d["ov"].get("hidden") is True}
        by_id = {d["id"]: d for d in self._decl}

        for d in self._decl:
            if d["track"] == "V1":
                continue
            if d["id"] in gone:
                # A sound taken out by hand is still followed by the piece that was split off it.
                if d["kind"] == "audio":
                    home = attach.get(d["id"])
                    if d.get("_fixed"):
                        self._go_along(d, seq, by_id)
                    elif home is not None and home not in gone:
                        d["_sf"] += by_id[home]["_sf"] - old[home][0]
                continue
            if d.get("over"):
                present = [i for i in d["over"] if i not in gone]
                if not present:
                    gone.add(d["id"])
                    continue
                mains = [i for i in present if i in pos]
                if len(mains) == len(present) and len(mains) > 1:
                    idx = sorted(pos[i] for i in mains)
                    if idx[-1] - idx[0] != len(idx) - 1:
                        self._warnings.append(
                            f"'{d['id']}' was shown over {', '.join(repr(i) for i in present)}, which the hand "
                            f"order no longer keeps together, so it is shown over '{present[0]}' only")
                        present = present[:1]
                d["_on"] = present
                spans = [(by_id[i]["_sf"], by_id[i]["_sf"] + by_id[i]["_nf"]) for i in present]
                sf, ef = _bmin(s for s, _ in spans), _bmax(e for _, e in spans)
                d["_sf"], d["start"] = sf, self._sec(sf)
                if d["track"] == "V2":
                    self._fit_layer(d, ef - sf)
                    d["follows"] = _bmin(present, key=lambda i: by_id[i]["_sf"])
                else:
                    d["_nf"], d["duration"] = ef - sf, self._sec(ef - sf)
            else:
                m = attach.get(d["id"])
                if m in gone:
                    gone.add(d["id"])
                    continue
                if m is not None:
                    shift = by_id[m]["_sf"] - old[m][0]
                    if shift:
                        d["_sf"] += shift
                        d["start"] = self._sec(d["_sf"])
                        for e in d.get("envelope") or []:
                            e["t"] = _r(e["t"] + shift / self._F)
                elif d.get("_fixed"):
                    self._go_along(d, seq, by_id)
                elif (d["track"] == "audio" and cursor > old_end and d["_sf"] + d["_nf"] >= old_end - 1
                      and d["_sf"] < old_end and self._after):
                    # Sound that ran to the end still does, as far as it lasts.
                    more = int(math.floor((d["media_duration"] - d["src_in"]) * self._F + 1e-3))
                    self._cut(d, _bmin(more, cursor - d["_sf"]))
                elif changed and cursor < d["_sf"] + d["_nf"] <= old_end:
                    # Left in place in time; what ended with the shots still ends with them.
                    if d["_sf"] >= cursor:
                        gone.add(d["id"])
                        continue
                    self._cut(d, cursor - d["_sf"])
        for track in ("V2", "text", "audio"):
            self._items[track] = [d for d in self._items[track] if d["id"] not in gone]
        self._items["V1"] = shown
        return seq, changed

    def _go_along(self, d, seq, by_id):
        """A line or an effect added by hand goes where the shot it was put over goes; music stays at its time."""
        on = d["ov"].get("on")
        if d["kind"] != "audio" or not isinstance(on, dict):
            return
        home = by_id.get(on.get("shot"))
        if home is None or home["track"] != "V1":
            return
        offset = _ov_num(on, "offset")
        if home["_hidden"]:
            # Its shot was taken out and it was not: it is heard where that shot would be now.
            after = [m for m in seq[seq.index(home) + 1:] if not m["_hidden"]]
            start = after[0]["_sf"] if after else self._cursor
        else:
            start = home["_sf"]
        # What belongs to a moment of the clip goes along when the clip starts later or earlier.
        tied = on.get("src")
        if (isinstance(tied, (int, float)) and not isinstance(tied, bool) and home["kind"] == "clip"
                and not home["_hidden"] and home["take"] == on.get("take")):
            offset -= (home["src_in"] - tied) / home["speed"]
        sf = d["_sf"] + start + self._fr(offset) - self._fr(d["_at"])
        early = (start if _ov_num(on, "offset") >= 0 and _ov_num(d["ov"], "shift") >= 0 and tied is not None else 0) - sf
        if 0 < early:
            # The part that was trimmed away with the picture is not heard over the shot before.
            early = _bmin(early, d["_nf"] - 1)
            sf += early
            d["_nf"] -= early
            d["duration"] = self._sec(d["_nf"])
            d["src_in"] = _r(d["src_in"] + early / self._F, 6)
        d["_sf"] = _bmax(0, sf)
        d["start"] = self._sec(d["_sf"])

    def _pieces(self):
        """The later piece of a split sound goes along when the shots move the sound it was cut from."""
        by_id = {d["id"]: d for d in self._decl}
        shown = {d["id"] for d in self._items["audio"]}
        done = set()

        def place(d):
            if "_piece" not in d or d["id"] in done:
                return
            done.add(d["id"])
            source, anchor = d["_piece"]
            of = by_id.get(source)
            if of is None or of["kind"] != "audio":
                return
            place(of)
            if source not in shown and of["ov"].get("hidden") is not True:
                shown.discard(d["id"])  # it went with its shot, and so does the rest of it
                return
            # Where the start of the recording would lie, without what was moved by hand.
            now = of["_sf"] / self._F - of["src_in"] - _ov_num(of["ov"], "shift")
            shift = self._fr(_bmax(0.0, d["_sf"] / self._F + now - anchor)) - d["_sf"]
            if shift:
                d["_sf"] += shift
                d["start"] = self._sec(d["_sf"])

        for d in list(self._items["audio"]):
            place(d)
        self._items["audio"] = [d for d in self._items["audio"] if d["id"] in shown]

    def _cut(self, d, frames):
        d["_nf"] = frames
        d["duration"] = self._sec(frames)
        if d["kind"] == "audio":
            d["src_out"] = _r(d["src_in"] + frames / self._F, 6)
            length = frames / self._F
            d["fade_in"] = _r(_bmin(d["_fades"][0], length))
            d["fade_out"] = _r(_bmin(d["_fades"][1], length))

    def _text_fades(self):
        shown = self._items["V1"]
        pos = {m["id"]: n for n, m in enumerate(shown)}
        for d in self._items["text"]:
            if d["_fade"] is not None:
                fi = fo = d["_fade"]
            elif d.get("over"):
                mains = [i for i in d.get("_on", d["over"]) if i in pos]
                fi = fo = 0.0
                if mains:
                    first = shown[_bmin(pos[i] for i in mains)]
                    last = shown[_bmax(pos[i] for i in mains)]
                    # Halved at a dissolve, where the words change over in its middle.
                    lap = 2 if self._rules >= 2 else 1
                    if lap == 2 and not _ov_num(d["ov"], "in_delta") and first["transition"]["kind"] in ("dissolve", "wipe"):
                        fi = first["transition"]["duration"] / 2
                    elif first["_sf"] == d["_sf"]:
                        fi = self._fade_of(first["transition"])
                    nxt = shown[pos[last["id"]] + 1] if pos[last["id"]] + 1 < len(shown) else None
                    if lap == 2 and nxt is not None and nxt["transition"]["kind"] in ("dissolve", "wipe"):
                        if not _ov_num(d["ov"], "out_delta"):
                            fo = nxt["transition"]["duration"] / 2
                    elif last["_sf"] + last["_nf"] == d["_sf"] + d["_nf"]:
                        if nxt is not None and nxt["transition"]["kind"] in ("dissolve", "wipe"):
                            fo = nxt["transition"]["duration"]
                        elif last.get("out"):
                            fo = last["out"]["duration"]
            else:
                fi = fo = 0.0
            half = d["duration"] / 2
            d["fade_in"], d["fade_out"] = _r(_bmin(fi, half), 6), _r(_bmin(fo, half), 6)

    @staticmethod
    def _fade_of(tr):
        if tr["kind"] in ("dissolve", "wipe"):
            return tr["duration"]
        if tr["kind"] == "dip":
            return _rt(tr["duration"] / 2)
        return 0.0

    # ---- result -----------------------------------------------------------------------

    def document(self):
        self._add_by_hand()
        natural = self._natural_order(self._items["V1"])
        removed = [{"id": m["id"], "label": m["label"], "kind": m["kind"], "line": m["line"],
                    **({"media_id": m["media_id"]} if m.get("media_id") is not None else {}),
                    **({"template": m["template"]} if m.get("template") else {})}
                   for t in ("V1", "V2", "text", "audio") for m in self._items[t]
                   if (m["_hidden"] if t == "V1" else m["ov"].get("hidden") is True)]
        removed += [{"id": m["id"], "label": m["label"], "kind": "audio", "line": m["line"],
                     "media_id": self.take(m["slot"]).media_id} for m in self._music if m["hidden"]]
        seq, _ = self._relayout()
        hand = [m["id"] for m in seq] != natural
        self._pieces()
        self._ending()
        self._follow_voices()
        self._time_layers()
        self._place_captions()
        self._time_text()
        self._say_captions()
        self._text_fades()
        ends = [i["_sf"] + i["_nf"] for t in ("V1", "V2", "text") for i in self._items[t]]
        frames = _bmax([self._cursor] + ends)
        duration = self._sec(frames)
        self._lay_music(frames)
        self._duck()
        for a in self._items["audio"]:
            if a["_sf"] + a["_nf"] > frames and self._rules >= 2 and a["_sf"] < frames:
                self._cut(a, frames - a["_sf"])
            elif a["_sf"] + a["_nf"] > frames:
                self._warnings.append(f"'{a['id']}' runs past the end of the video ({duration:g}s) and is cut there")
        if frames <= 0:
            self._warnings.append("the program declared nothing to show, so the video is empty")
        place = 0
        for it in self._items["V1"]:
            place += it["kind"] != "card"
            if it["_unnamed"]:
                it["label"] = f"Shot {place}"
        for t in self._items.values():
            for it in t:
                for k in [k for k in it if k.startswith("_")]:
                    del it[k]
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
                                                            "width", "height", "fps", "has_audio", "marks", "sound")
                                if k != "sound" or t.get(k)}
                                     for t in takes]}
        for name in self._take_edits:
            if name not in self._slots:
                self._warnings.append(f"a take was chosen for slot '{name}', which no longer exists")
        for name in self._values:
            if name not in self._param_names and name not in (END_FADE, SHAPE):
                self._warnings.append(f"knob '{name}' has an edited value but the program no longer has that knob")
        orphans = [{"id": i, "keys": sorted(o)} for i, o in self._overrides.items()
                   if i not in self._ids and isinstance(o, dict) and o]
        return {
            "width": self._w, "height": self._h, "shape": [self.width, self.height], "fps": self.fps, "background": self.background,
            "rules": self._rules,
            **({"music_loops": self._music_loops} if self._music_loops else {}),
            "end_fade": self._end_fade,
            "duration": duration,
            "params": self._params,
            "tracks": [{"id": t, "kind": "video" if t in VIDEO_TRACKS else t, "items": self._items[t]}
                       for t in TRACK_ORDER],
            "slots": slots,
            "order": {"program": natural, "hand": hand},
            "removed": removed,
            "orphans": orphans,
            **({"unheard": self._unheard} if self._unheard else {}),
            "warnings": self._warnings,
        }


def _given(**settings):
    """The settings a call was given: the ones left out keep their defaults."""
    return {k: v for k, v in settings.items() if v is not None}


def _adjust(value, what):
    """{name: -1..1} without what is zero, or None."""
    if value is None:
        return None
    if not isinstance(value, dict) or any(k not in ADJUSTMENTS for k in value):
        raise ProgramError(f"{what} must be a dict with any of {', '.join(ADJUSTMENTS)}, each from -1 to 1, got {value!r}")
    out = {k: _r(_num(value[k], f"{what} {k}", minimum=-1.0, maximum=1.0), 3) for k in ADJUSTMENTS if value.get(k) is not None}
    return {k: v for k, v in out.items() if v} or None


def _move(value, what):
    """{"kind", "amount"} of a movement given as a kind, (kind, amount) or that dict; None for none."""
    kind, amount, span = value, None, None
    if isinstance(value, dict):
        kind, amount, span = value.get("kind"), value.get("amount"), value.get("span")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        kind, amount = value
    if kind in (None, "none"):
        return None
    if kind not in MOVES:
        raise ProgramError(f"{what} must be one of {', '.join(MOVES)}, or a pair of that and how far (0.02 to 1), got {value!r}")
    amount = MOVE_AMOUNT if amount is None else _num(amount, f"{what} amount", minimum=MOVE_RANGE[0], maximum=MOVE_RANGE[1])
    move = {"kind": kind, "amount": _r(amount, 3)}
    if span is not None:
        # The stretch of the movement a piece of a split shot goes on with.
        if not isinstance(span, (list, tuple)) or len(span) != 2:
            raise ProgramError(f"{what} span must be two numbers from 0 to 1, got {span!r}")
        move["span"] = [_r(_num(v, f"{what} span", minimum=0.0, maximum=1.0), 4) for v in span]
    return move


def _dips(spoken, down):
    """Envelope points that go down by `down` dB while something is heard, without pumping between lines."""
    quiet = []
    for s, e in sorted(spoken):
        if quiet and s - quiet[-1][1] < 1.2:
            quiet[-1][1] = _bmax(quiet[-1][1], e)
        else:
            quiet.append([s, e])
    points = []
    for s, e in quiet if down else []:
        points += [(s - 0.3, 0.0), (s, down), (e, down), (e + 0.5, 0.0)]
    return points


def _hand_speed(ov):
    v = ov.get("speed")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        return None
    return _bmin(_bmax(float(v), SPEED_RANGE[0]), SPEED_RANGE[1])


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


def build_timeline(fn, slots, edits, rules=None):
    """Run a decorated build function and return the timeline document."""
    p = Production(fn.__production__, slots, edits, rules)
    fn(p)
    overrides = (edits or {}).get("overrides") or {}
    if p._rules >= 3 and any(isinstance(o, dict) and LENGTH_KEYS & set(o) for o in overrides.values()):
        p._keep_with_shots(_as_written(fn, slots, edits, rules))
    return p.document()


# The hand edits that change how long a shot is.
LENGTH_KEYS = {"in_delta", "out_delta", "dur_delta", "freeze", "speed"}


def _as_written(fn, slots, edits, rules):
    """The production before any length was changed by hand, or None when the program can't run that way."""
    plain = {i: {k: v for k, v in o.items() if k not in LENGTH_KEYS and k != "trim_take"}
             for i, o in (edits.get("overrides") or {}).items() if isinstance(o, dict)}
    natural = Production(fn.__production__, slots, {**edits, "overrides": plain}, rules)
    builtins = fn.__globals__.get("__builtins__")
    said = builtins.get("print") if isinstance(builtins, dict) else None
    try:
        if said is not None:
            builtins["print"] = lambda *a, **k: None  # what it prints was printed already
        fn(natural)
    except Exception:
        return None
    finally:
        if said is not None:
            builtins["print"] = said
    return natural
