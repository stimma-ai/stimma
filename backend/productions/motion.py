"""How drawn elements move: keyframes, easing, and the presets that write keyframes.

A keyframe is ``[t, value, ease]``: ``t`` is seconds from the element's start, or, when negative,
seconds before its end, so a way out stays at the end when the element gets longer. ``ease`` is how
the value arrives at that keyframe. Before the first keyframe the value is the first one's; after
the last, the last one's.

Two kinds of property:

* Moved by the compositor (the player and the exporter do the same math): ``x`` and ``y`` (shift,
  as fractions of the frame's width and height), ``scale``, ``rotation`` (degrees) and ``opacity``.
  Changing these never draws anything again.
* Drawn (part of each frame): ``blur`` (of the letters' size), ``color`` (the letters' color),
  ``tracking`` (as in a style), ``reveal`` (0 to 1: how much of the words is out, ``by``
  letters, words, a typewriter or a wipe), ``draw`` (0 to 1: the outlines drawing themselves
  on) and ``progress`` (0 to 1: how far a counter has counted or a bar has filled). Frames only
  differ where these do.

Presets (``enter=`` and ``exit=``) are written out as ordinary keyframes, which can then be
changed like any other. A fourth value says where a keyframe came from ("enter", "exit", or "hand"
for one the person added), so that another preset replaces exactly the keyframes of the one before.

Pure on purpose: the program worker imports it on every run, and the editor mirrors it in
``frontend/src/production/motion.ts``. A change here that moves a pixel needs the same change there.
"""

import math

MOVED = ("x", "y", "scale", "rotation", "opacity")
DRAWN = ("blur", "color", "tracking", "reveal", "draw", "progress")
PROPS = MOVED + DRAWN
EASES = ("linear", "smooth", "in", "out", "snappy", "overshoot", "anticipate")
REVEAL_BY = ("letters", "words", "typewriter", "wipe")
DEFAULTS = {"x": 0.0, "y": 0.0, "scale": 1.0, "rotation": 0.0, "opacity": 1.0, "blur": 0.0, "reveal": 1.0, "draw": 1.0,
            "progress": 1.0}
LIMITS = {"x": (-2.0, 2.0), "y": (-2.0, 2.0), "scale": (0.0, 20.0), "rotation": (-3600.0, 3600.0), "opacity": (0.0, 1.0),
          "blur": (0.0, 2.0), "tracking": (-200.0, 1000.0), "reveal": (0.0, 1.0), "draw": (0.0, 1.0),
          "progress": (0.0, 1.0)}
ENTER = ("fade", "slide", "pop", "blur", "spread", "wipe", "typewriter", "words", "letters", "draw")
EXIT = ("fade", "slide", "pop", "blur", "spread", "wipe")
MARKS = ("enter", "exit", "hand")
DIRECTIONS = ("up", "down", "left", "right")
MAX_KEYS = 400


class MotionError(ValueError):
    pass


# ---- easing --------------------------------------------------------------------------------------

def ease(name, p):
    p = 0.0 if p <= 0 else 1.0 if p >= 1 else p
    if name == "linear":
        return p
    if name == "in":
        return p * p * p
    if name == "out":
        return 1 - (1 - p) ** 3
    if name == "snappy":
        return 1 - (1 - p) ** 5
    if name == "overshoot":
        s = 1.70158
        q = p - 1
        return 1 + (s + 1) * q * q * q + s * q * q
    if name == "anticipate":
        s = 1.70158
        return (s + 1) * p * p * p - s * p * p
    # smooth: in and out
    return 4 * p * p * p if p < 0.5 else 1 - (-2 * p + 2) ** 3 / 2


# ---- checking ------------------------------------------------------------------------------------

def _num(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise MotionError(f"{what} must be a number, got {v!r}")
    return float(v)


def _color(v, what):
    s = v.strip() if isinstance(v, str) else ""
    hexdigits = "0123456789abcdefABCDEF"
    if s.startswith("#") and len(s) == 4 and all(c in hexdigits for c in s[1:]):
        s = "#" + "".join(c * 2 for c in s[1:])
    if not (s.startswith("#") and len(s) == 7 and all(c in hexdigits for c in s[1:])):
        raise MotionError(f"{what} must be a color like \"#1A2B3C\", got {v!r}")
    return s.upper()


def check_keys(prop, keys, what):
    """[[t, value, ease], ...] for one property, from (t, value) or (t, value, ease) pairs."""
    if prop not in PROPS:
        raise MotionError(f"{what}: there is no {prop!r} to move; it moves: {', '.join(PROPS)}")
    if not isinstance(keys, (list, tuple)) or not keys:
        raise MotionError(f"{what} {prop} must be a list of (seconds, value) or (seconds, value, ease)")
    out = []
    for k in keys:
        mark = [k[3]] if isinstance(k, (list, tuple)) and len(k) == 4 and k[3] in MARKS else []
        if not isinstance(k, (list, tuple)) or len(k) - len(mark) not in (2, 3):
            raise MotionError(f"{what} {prop}: a keyframe is (seconds, value) or (seconds, value, ease), got {k!r}")
        t = round(_num(k[0], f"{what} {prop} time"), 4)
        if prop == "color":
            v = _color(k[1], f"{what} {prop}")
        else:
            v = _num(k[1], f"{what} {prop} value")
            lo, hi = LIMITS[prop]
            if not lo <= v <= hi:
                raise MotionError(f"{what} {prop} must be from {lo:g} to {hi:g}, got {v:g}")
            v = round(v, 4)
        e = k[2] if len(k) > 2 else "smooth"
        if e not in EASES:
            raise MotionError(f"{what} {prop}: ease {e!r} is unknown; use one of: {', '.join(EASES)}")
        out.append([t, v, e, *mark])
    if len(out) > MAX_KEYS:
        raise MotionError(f"{what} {prop}: at most {MAX_KEYS} keyframes")
    return out


def check(motion, what, *, base_tracking=0, fill_color="#FFFFFF"):
    """A whole motion: {"keys": {prop: [[t, v, e]]}, "by": how words are revealed, "enter", "exit", "times"}."""
    if motion is None:
        return None
    if not isinstance(motion, dict):
        raise MotionError(f"{what} motion must be a dict of keyframes by property, got {motion!r}")
    out = {"keys": {}}
    unknown = set(motion) - {"keys", "by", "enter", "exit", "times", "own"}
    if unknown:
        raise MotionError(f"{what} motion has no {', '.join(sorted(unknown))}")
    for prop, keys in (motion.get("keys") or {}).items():
        if isinstance(keys, (list, tuple)) and not keys:
            continue  # no keyframes left: the property stays as drawn
        out["keys"][prop] = check_keys(prop, keys, what)
    by = motion.get("by")
    if by is not None:
        if by not in REVEAL_BY:
            raise MotionError(f"{what}: words come out by {', '.join(REVEAL_BY)}, not {by!r}")
        out["by"] = by
    times = motion.get("times")
    if times is not None:
        if not isinstance(times, (list, tuple)) or not all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in times):
            raise MotionError(f"{what}: times must be a list of seconds, one per word")
        out["times"] = [round(float(t), 4) for t in times][:MAX_KEYS]
    for side in ("enter", "exit"):
        if motion.get(side) is not None:
            out[side] = motion[side]
    return out


# ---- presets -------------------------------------------------------------------------------------

def preset(side, spec, what, *, base_tracking=0):
    """The keyframes an enter or exit preset writes: ({prop: keys}, by, the preset as given back)."""
    if isinstance(spec, str):
        spec = {"kind": spec}
    if not isinstance(spec, dict) or "kind" not in spec:
        raise MotionError(f"{what} {side} must be a name like \"fade\" or {{\"kind\": \"slide\", \"dur\": 0.5}}")
    names = ENTER if side == "enter" else EXIT
    kind = spec["kind"]
    if kind not in names:
        raise MotionError(f"{what}: {side}={kind!r} is unknown; use one of: {', '.join(names)}")
    unknown = set(spec) - {"kind", "dur", "from", "delay", "ease"}
    if unknown:
        raise MotionError(f"{what} {side} has no {', '.join(sorted(unknown))}; it takes kind, dur, from, delay and ease")
    default_dur = {"typewriter": 1.0, "words": 0.9, "letters": 0.8, "draw": 1.2}.get(kind, 0.5)
    dur = _num(spec.get("dur", default_dur), f"{what} {side} dur")
    if not 0.04 <= dur <= 10:
        raise MotionError(f"{what} {side} dur must be from 0.04 to 10 seconds")
    delay = _num(spec.get("delay", 0.0), f"{what} {side} delay")
    direction = spec.get("from", "down" if side == "enter" else "down")
    if direction not in DIRECTIONS:
        raise MotionError(f"{what} {side} from must be one of: {', '.join(DIRECTIONS)}")
    e = spec.get("ease", "out" if side == "enter" else "in")
    if e not in EASES:
        raise MotionError(f"{what} {side} ease must be one of: {', '.join(EASES)}")
    given = {"kind": kind, "dur": round(dur, 4)}
    for k in ("from", "delay", "ease"):
        if k in spec:
            given[k] = spec[k]

    # Seconds from the start for a way in; before the end (negative) for a way out.
    if side == "enter":
        a, b = delay, delay + dur
    else:
        a, b = -(dur + delay), -delay if delay else -0.0001

    def ramp(prop, hidden, shown, how=e):
        if side == "enter":
            return {prop: [[round(a, 4), hidden, "linear"], [round(b, 4), shown, how]]}
        return {prop: [[round(a, 4), shown, "linear"], [round(b, 4), hidden, how]]}

    keys, by = {}, None
    shift = 0.06
    dx, dy = {"up": (0, -shift), "down": (0, shift), "left": (-shift, 0), "right": (shift, 0)}[direction]
    if kind == "fade":
        keys.update(ramp("opacity", 0.0, 1.0))
    elif kind == "slide":
        keys.update(ramp("opacity", 0.0, 1.0, "out" if side == "enter" else "in"))
        if dx:
            keys.update(ramp("x", dx if side == "enter" else -dx, 0.0))
        if dy:
            keys.update(ramp("y", dy if side == "enter" else -dy, 0.0))
    elif kind == "pop":
        keys.update(ramp("opacity", 0.0, 1.0, "out"))
        keys.update(ramp("scale", 0.6, 1.0, "overshoot" if side == "enter" else "anticipate"))
    elif kind == "blur":
        keys.update(ramp("opacity", 0.0, 1.0, "out"))
        keys.update(ramp("blur", 0.35, 0.0))
    elif kind == "spread":
        keys.update(ramp("opacity", 0.0, 1.0, "out"))
        keys.update(ramp("tracking", float(base_tracking) + 400.0, float(base_tracking)))
    elif kind in ("wipe", "typewriter", "words", "letters"):
        keys.update(ramp("reveal", 0.0, 1.0, "linear" if kind == "typewriter" else e))
        by = kind
    elif kind == "draw":
        keys.update(ramp("draw", 0.0, 1.0, "smooth"))
    for ks in keys.values():
        for k in ks:
            k.append(side)
    return keys, by, given


# ---- values at a time ----------------------------------------------------------------------------

def _resolved(keys, dur):
    out = [((k[0] if k[0] >= 0 else max(0.0, dur + k[0])), k[1], k[2]) for k in keys]
    out.sort(key=lambda k: k[0])
    return out


def _mix(a, b, p):
    if isinstance(a, str):
        ra, ga, ba = int(a[1:3], 16), int(a[3:5], 16), int(a[5:7], 16)
        rb, gb, bb = int(b[1:3], 16), int(b[3:5], 16), int(b[5:7], 16)
        # An ease that overshoots goes past the two colors, not past what a channel holds.
        return "#" + "".join(f"{min(255, max(0, round(u + (v - u) * p))):02X}" for u, v in ((ra, rb), (ga, gb), (ba, bb)))
    return a + (b - a) * p


def value(keys, t, dur, default):
    """A property's value `t` seconds into an element `dur` seconds long."""
    if not keys:
        return default
    ks = _resolved(keys, dur)
    if t <= ks[0][0]:
        return ks[0][1]
    for (t0, v0, _), (t1, v1, e1) in zip(ks, ks[1:]):
        if t < t1:
            if t1 - t0 <= 1e-9:
                return v1
            return _mix(v0, v1, ease(e1, (t - t0) / (t1 - t0)))
    return ks[-1][1]


def values(motion, t, dur, props, defaults=None):
    """Every one of `props` at `t`, rounded so frames that look the same share a key."""
    keys = (motion or {}).get("keys") or {}
    out = {}
    for prop in props:
        d = (defaults or {}).get(prop, DEFAULTS.get(prop))
        v = value(keys.get(prop), t, dur, d)
        out[prop] = round(v, 4) if isinstance(v, float) else v
    return out


def moves(motion):
    """Whether the compositor moves this element at all."""
    keys = (motion or {}).get("keys") or {}
    return any(keys.get(p) for p in MOVED)


def draws(motion):
    """Which drawn properties change over time."""
    keys = (motion or {}).get("keys") or {}
    return [p for p in DRAWN if keys.get(p)]


def unit_progress(reveal, n, i, by, span=None):
    """How far unit `i` of `n` is out (0..1) when the whole is `reveal` out, for letters and words."""
    if n <= 0:
        return 1.0
    if by == "typewriter":
        return 1.0 if i < round(reveal * n) else 0.0
    span = span if span is not None else (2.0 if by == "letters" else 1.5)
    p = reveal * (n - 1 + span) - i
    return max(0.0, min(1.0, p / span))


def timed_progress(t, times, i, length=0.25):
    """Unit `i`'s progress when each unit comes out at its own time (words following a voice)."""
    if i >= len(times):
        return 1.0
    return max(0.0, min(1.0, (t - times[i]) / length))
