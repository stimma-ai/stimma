"""Output sizing for models with a fixed size list or a size envelope.

These rules decide which native size to request from a model and how to shape
the input and output around it. The frontend runs the same rules
(frontend/src/utils/sizing.ts) for its size picker; both implementations are
checked against the shared vectors in frontend/tests/fixtures/sizingVectors.json,
so a rule change must land in both places at once.

Principles: never resample model output (cropping is the only output
operation), keep the edit base's pixels aligned, keep the user's shape, and
never request a bigger price tier just to crop it away.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Desktop-only job parameter: {"target": [w, h], "frame": bool}. The user's
# target size (not a native pair) and whether input_images[0] is the edit base.
# The generation queue plans the native request from it and strips it before
# the provider call.
SIZING_PARAM = "_size_request"

Pair = Tuple[int, int]
Rect = Dict[str, int]  # {"x", "y", "width", "height"}

_EPS = 1e-12


def _lr(w: float, h: float) -> float:
    return math.log(w / h)


def _js_round(v: float) -> int:
    """Math.round: halves round up, so both languages agree on .5."""
    return int(math.floor(v + 0.5))


def nearest_allowed(allowed: Sequence[Sequence[int]], w: float, h: float) -> Pair:
    """Nearest listed pair by shape first, then the largest size that does not overshoot."""
    for p in allowed:
        if p[0] == w and p[1] == h:
            return int(p[0]), int(p[1])
    t = _lr(w, h)

    def d(p):
        return abs(_lr(p[0], p[1]) - t)

    best = min(d(p) for p in allowed)
    band = [p for p in allowed if d(p) <= best + 0.02]
    area = w * h
    pick = None
    for p in band:
        if p[0] * p[1] <= 1.05 * area and (pick is None or p[0] * p[1] > pick[0] * pick[1]):
            pick = p
    if pick is None:
        for p in band:
            if pick is None or p[0] * p[1] < pick[0] * pick[1]:
                pick = p
    return int(pick[0]), int(pick[1])


def crop_to(pw: int, ph: int, tw: float, th: float) -> Rect:
    """Largest tw:th rectangle centered inside pw×ph, rounded to whole pixels."""
    r = tw / th
    if pw / ph > r:
        ch = ph
        cw = min(pw, _js_round(ph * r))
    else:
        cw = pw
        ch = min(ph, _js_round(pw / r))
    return {"x": (pw - cw) // 2, "y": (ph - ch) // 2, "width": int(cw), "height": int(ch)}


def plan_crop(allowed: Sequence[Sequence[int]], tw: int, th: int) -> Dict[str, Any]:
    """No frame: generate at a native pair and center-crop the output to the target shape."""
    if any(p[0] == tw and p[1] == th for p in allowed):
        return {"request": (int(tw), int(th)), "crop": None}
    cands = []
    for p in allowed:
        r = crop_to(p[0], p[1], tw, th)
        a = r["width"] * r["height"]
        cands.append({"p": p, "r": r, "waste": 1 - a / (p[0] * p[1]), "a": a})
    min_waste = min(c["waste"] for c in cands)
    limit = max(0.10, min_waste + 0.02)
    eligible = [c for c in cands if c["waste"] <= limit + _EPS]
    area = tw * th
    pick = None
    for c in eligible:
        if c["a"] <= 1.05 * area and (pick is None or c["a"] > pick["a"]):
            pick = c
    if pick is None:
        min_a = min(c["a"] for c in eligible)
        for c in eligible:
            if c["a"] <= 1.25 * min_a and (
                pick is None
                or c["waste"] < pick["waste"] - _EPS
                or (abs(c["waste"] - pick["waste"]) <= _EPS and c["a"] < pick["a"])
            ):
                pick = c
    p, r = pick["p"], pick["r"]
    crop = None if (r["width"] == p[0] and r["height"] == p[1]) else r
    return {"request": (int(p[0]), int(p[1])), "crop": crop}


def plan_edit(allowed: Sequence[Sequence[int]], sw: int, sh: int,
              target_area: Optional[float] = None) -> Dict[str, Any]:
    """Fit the entire edit base inside the selected native price tier."""
    k = math.sqrt(target_area / (sw * sh)) if target_area else 1.0
    P = nearest_allowed(allowed, _js_round(sw * k), _js_round(sh * k))
    return _fit_frame(P, sw, sh, allow_trim=False)


def _fit_frame(P: Pair, sw: int, sh: int, *, allow_trim: bool) -> Dict[str, Any]:
    # Only envelope models may trim. Fixed lists use the same content rectangle
    # for input placement and output extraction, including odd padding.
    t = crop_to(sw, sh, P[0], P[1])
    trimmed = 1 - t["width"] * t["height"] / (sw * sh)
    if sw * P[1] == sh * P[0] or (allow_trim and trimmed <= 0.10 + _EPS):
        source_crop = None if (t["width"] == sw and t["height"] == sh) else t
        return {"request": P, "mode": "trim", "sourceCrop": source_crop, "outputCrop": None}
    s = min(P[0] / sw, P[1] / sh)
    cw, ch = max(1, _js_round(sw * s)), max(1, _js_round(sh * s))
    content = {"x": (P[0] - cw) // 2, "y": (P[1] - ch) // 2, "width": cw, "height": ch}
    return {"request": P, "mode": "pad", "content": content, "outputCrop": content}


def plan_final_size(plan: Dict[str, Any]) -> Pair:
    """The size a plan's output ends up at, after any crop."""
    crop = plan.get("outputCrop") if "mode" in plan else plan.get("crop")
    if crop:
        return crop["width"], crop["height"]
    return tuple(plan["request"])  # type: ignore[return-value]


@dataclass(frozen=True)
class Envelope:
    min_pixels: float = 0
    max_pixels: float = math.inf
    min_aspect: float = 0
    max_aspect: float = math.inf
    min_width: float = 1
    max_width: float = math.inf
    min_height: float = 1
    max_height: float = math.inf
    step: int = 1


def _num(v: Any, fallback: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return fallback
    return x if math.isfinite(x) else fallback


def allowed_dimensions(props: Optional[Dict[str, Any]]) -> Optional[List[List[int]]]:
    dims = ((props or {}).get("width") or {}).get("x-allowed-dimensions")
    return dims if isinstance(dims, list) and dims else None


def envelope_from_schema(props: Optional[Dict[str, Any]]) -> Optional[Envelope]:
    """The envelope a tool advertises on its width property, or None."""
    w = (props or {}).get("width")
    if not isinstance(w, dict):
        return None
    keys = ("x-min-pixels", "x-max-pixels", "x-min-aspect", "x-max-aspect")
    if not any(w.get(k) is not None for k in keys):
        return None
    h = (props or {}).get("height") or w
    return Envelope(
        min_pixels=_num(w.get("x-min-pixels"), 0),
        max_pixels=_num(w.get("x-max-pixels"), math.inf),
        min_aspect=_num(w.get("x-min-aspect"), 0),
        max_aspect=_num(w.get("x-max-aspect"), math.inf),
        min_width=_num(w.get("minimum"), 1),
        max_width=_num(w.get("maximum"), math.inf),
        min_height=_num(h.get("minimum"), 1),
        max_height=_num(h.get("maximum"), math.inf),
        step=max(1, int(_num(w.get("x-step"), 1))),
    )


def _grid_pair(env: Envelope, fw: float, fh: float, ratio: float) -> Optional[Pair]:
    """The step-grid pair inside the envelope closest to fw×fh at ``ratio``.
    Mirrors gridPair in the frontend: widths near the ideal first, then the
    whole width range; only division and multiplication feed the comparison."""
    step = env.step
    area = fw * fh
    # Width range any legal pair can have, from the axis, area and aspect bounds.
    # The tallest legal height is the max height floored to the step grid.
    h_top = math.floor(env.max_height / step + 1e-9) * step if math.isfinite(env.max_height) else math.inf
    w_low = max(env.min_width, env.min_height * env.min_aspect,
                env.min_pixels / h_top if math.isfinite(h_top) and h_top > 0 else 0)
    w_cap = min(env.max_width, env.max_pixels / max(env.min_height, 1), env.max_height * env.max_aspect)
    w_min = max(step, math.ceil(w_low / step - 1e-9) * step)
    w_max = math.floor(w_cap / step + 1e-9) * step if math.isfinite(w_cap) else math.inf

    def scan(start, stop):
        best, best_cost = None, math.inf
        w = start
        while w <= stop:
            h_lo = max(env.min_height, env.min_pixels / w, w / env.max_aspect)
            h_hi = min(env.max_height, env.max_pixels / w,
                       w / env.min_aspect if env.min_aspect > 0 else math.inf)
            lo = math.ceil(h_lo / step - 1e-9) * step
            hi = math.floor(h_hi / step + 1e-9) * step if math.isfinite(h_hi) else math.inf
            if lo <= hi:
                h = min(hi, max(lo, _js_round(w / ratio / step) * step))
                cost = abs(w / h / ratio - 1) + 0.25 * abs((w * h) / area - 1)
                if cost < best_cost:
                    best, best_cost = (int(w), int(h)), cost
            w += step
        return best

    near = scan(max(w_min, math.floor(fw * 0.75 / step) * step),
                min(w_max, math.ceil(fw * 1.34 / step) * step))
    if near:
        return near
    # Nothing legal near the ideal: search every width the bounds allow (or,
    # with no upper bound at all, a wide band above the ideal).
    stop = w_max if math.isfinite(w_max) else max(w_min, math.ceil(fw * 64 / step) * step) + 64 * step
    return scan(w_min, stop)


def _axis_pair(env: Envelope, fw: float, fh: float) -> Pair:
    """Last resort for an envelope no pair can satisfy: whole steps, clamped per axis."""
    step = env.step

    def axis(v, lo_b, hi_b):
        x = max(math.ceil(lo_b / step - 1e-9) * step, _js_round(v / step) * step, step)
        if math.isfinite(hi_b):
            x = min(max(step, math.floor(hi_b / step + 1e-9) * step), x)
        return int(x)

    return axis(fw, env.min_width, env.max_width), axis(fh, env.min_height, env.max_height)


def fit_envelope(env: Envelope, w: float, h: float) -> Tuple[int, int, bool]:
    """Bring a size inside an envelope: scale uniformly into the pixel bounds,
    clamp the shape into the aspect bounds, fit the per-axis bounds, round to
    the step, then recheck after rounding. Returns (width, height, aspect_clamped)."""
    area = min(max(w * h, env.min_pixels), env.max_pixels)
    ratio = w / h
    clamped = False
    if ratio > env.max_aspect:
        ratio, clamped = env.max_aspect, True
    if ratio < env.min_aspect:
        ratio, clamped = env.min_aspect, True
    fw = math.sqrt(area * ratio)
    fh = fw / ratio
    down = min(1.0, env.max_width / fw, env.max_height / fh)
    fw, fh = fw * down, fh * down
    up = max(1.0, env.min_width / fw, env.min_height / fh)
    fw, fh = fw * up, fh * up

    # Pick the grid pair that meets every bound at once (axis, area and
    # aspect) and comes closest to the ideal shape, then size.
    rw, rh = _grid_pair(env, fw, fh, ratio) or _axis_pair(env, fw, fh)
    return rw, rh, clamped


def plan_job(target: Sequence[int], frame: Optional[Sequence[int]],
             allowed: Optional[Sequence[Sequence[int]]],
             envelope: Optional[Envelope]) -> Optional[Dict[str, Any]]:
    """Native request and output crop for a job; None for a freeform tool.
    ``frame`` is the edit base's size when the first input image is the frame."""
    tw, th = int(target[0]), int(target[1])
    if allowed:
        if frame:
            return plan_edit(allowed, int(frame[0]), int(frame[1]), tw * th)
        return plan_crop(allowed, tw, th)
    if envelope is not None:
        fw, fh, clamped = fit_envelope(envelope, tw, th)
        if frame:
            return _fit_frame((fw, fh), int(frame[0]), int(frame[1]), allow_trim=True)
        if clamped:
            return plan_crop([[fw, fh]], tw, th)
        return {"request": (fw, fh), "crop": None}
    return None


def edit_levels(allowed: Sequence[Sequence[int]], sw: int, sh: int) -> List[Dict[str, Pair]]:
    """Sizes an edit of a sw×sh frame can come back at: one per native size
    tier, smallest first. The target keeps the frame's shape at that tier's area.
    Mirrors editLevels in the frontend picker."""
    out: List[Dict[str, Pair]] = []
    seen = set()
    for area in sorted({p[0] * p[1] for p in allowed}):
        k = math.sqrt(area / (sw * sh))
        target = (max(1, _js_round(sw * k)), max(1, _js_round(sh * k)))
        plan = plan_edit(allowed, sw, sh, target[0] * target[1])
        if plan["request"] in seen:
            continue
        seen.add(plan["request"])
        # Saved tiers used the old trim-or-pad short edge. Keep that key so
        # padding cannot promote an existing choice to a larger native request.
        tier_size = plan_final_size(_fit_frame(plan["request"], sw, sh, allow_trim=True))
        out.append({"target": target, "request": plan["request"], "final": plan_final_size(plan),
                    "tierSize": tier_size})
    return out


def level_by_tier(levels: List[Dict[str, Pair]], tier: float) -> Optional[Dict[str, Pair]]:
    """The level whose saved short edge is nearest ``tier`` (ties go to the smaller)."""
    best, best_d = None, math.inf
    for level in levels:
        d = abs(min(level.get("tierSize", level["final"])) - tier)
        if d < best_d:
            best, best_d = level, d
    return best
