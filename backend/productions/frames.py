"""Frames of drawn video graphics: what they are called, where they are kept, and who draws them.

Playback never draws. Every drawn element (words today; shapes, arrows and templates after) is
turned into frames ahead of time, and the player and the exporter show the same frames.

* **Keys.** A frame's key is a hash of everything that sets its pixels: the drawing engine's
  version, the element's full drawing description, the values that change over time at that
  frame, its rect and its scale. An element that does not change is one frame for its whole length.
* **Two sizes.** Each frame is drawn small first (``low``, about 960 pixels on the long side) and
  then at the video's size (``full``). The player shows the small one until the full one is ready;
  export uses only full ones.
* **Storage.** Frames are PNG files with straight alpha, each the size of its element's rect, under
  the app's cache folder. They survive restarts; the least recently used go when the folder grows
  past its limit.
* **Drawing.** A pool of threads draws frames in the background as soon as a timeline names them:
  frames near the playhead first (small, then full), then the rest. The frame under a scrub jumps
  the queue. doodla does its work without holding the GIL, so threads draw in parallel. Frames of
  an agent's own drawing (``p.drawing``) run in the Prints sandbox, a run of nearby frames to a
  process (doodla's ``render_frames``), because a process costs more to start than a frame to draw.

The editor asks how far along a timeline's frames are with its ``token`` (``status``); the player
shows what is ready and a thin bar for what is not.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import math
import os
import shutil
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from productions import graphics, looks, motion

LOW_LONG_EDGE = 960
NEAR = 4.0                      # seconds around the playhead drawn before the rest
MAX_BYTES = 3 * 1024 ** 3       # the folder's limit
EVICT_EVERY = 200               # frames written between checks of the folder's size
MAX_PLANS = 64
MAX_JOBS = 20000
MAX_LAYOUTS = 512
# Frames of one agent drawing (p.drawing) drawn by one sandboxed process: many, as the process costs more
# to start than a frame does to draw. A frame a scrub asks for is drawn alone, so nothing waits on others.
PROGRAM_BATCH = 24


def low_scale(width: int, height: int) -> float | None:
    """The small frames' scale, or None when the video is small enough to draw full size at once."""
    s = LOW_LONG_EDGE / max(int(width), int(height), 1)
    return None if s >= 0.8 else round(s, 4)


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]


def frame_key(spec: dict, rect: dict, scale: float, at: dict | None = None) -> str:
    return _digest({"v": graphics.ENGINE_VERSION, "spec": spec, "rect": rect, "scale": scale, "at": at or {}})


def is_key(key: str) -> bool:
    return isinstance(key, str) and len(key) == 32 and all(c in "0123456789abcdef" for c in key)


# ---- storage -------------------------------------------------------------------------------------

class Store:
    def __init__(self, root: Path, max_bytes: int = MAX_BYTES):
        self.root = Path(root)
        self.max_bytes = max_bytes
        self._writes = 0
        self._lock = threading.Lock()

    def path(self, key: str) -> Path:
        if not is_key(key):
            raise ValueError(f"not a frame key: {key!r}")
        return self.root / key[:2] / f"{key}.png"

    def has(self, key: str) -> bool:
        return self.path(key).is_file()

    def touch(self, key: str) -> None:
        """Mark a frame as just used, so it is the last to go."""
        try:
            os.utime(self.path(key))
        except OSError:
            pass

    def wrote(self) -> None:
        with self._lock:
            self._writes += 1
            due = self._writes % EVICT_EVERY == 0
        if due:
            self.evict()

    def evict(self) -> int:
        """Remove the least recently used frames until the folder is under 80% of its limit."""
        files = []
        total = 0
        if not self.root.is_dir():
            return 0
        for sub in self.root.iterdir():
            if not sub.is_dir():
                continue
            if len(sub.name) != 2:
                # Not a folder of frames (sequences were once kept here): it goes whole.
                shutil.rmtree(sub, ignore_errors=True)
                continue
            for f in sub.iterdir():
                try:
                    st = f.stat()
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, f))
                total += st.st_size
        if total <= self.max_bytes:
            return 0
        files.sort()
        removed = 0
        goal = self.max_bytes * 0.8
        for _, size, f in files:
            if total <= goal:
                break
            try:
                f.unlink()
                total -= size
                removed += 1
            except OSError:
                pass
        return removed


# ---- what a timeline needs -----------------------------------------------------------------------

@dataclass
class Job:
    key: str
    spec: dict
    lay: dict
    scale: float
    low: bool
    # Seconds of the timeline the frame is on screen: (start, end).
    spans: list = field(default_factory=list)
    # Frames of one agent drawing share this (all but their t): they are drawn together.
    batch: str | None = None

    def __post_init__(self):
        sp = self.spec
        if sp.get("kind") == "graphic" and (sp.get("element") or {}).get("type") == "program" and self.batch is None:
            anim = {k: v for k, v in (sp.get("anim") or {}).items() if k != "t"}
            self.batch = _digest([dict(sp, anim=anim), self.lay["rect"], self.scale])


@dataclass
class Plan:
    token: str
    keys: list
    done: list = field(default_factory=list)
    done_set: set = field(default_factory=set)
    failed: dict = field(default_factory=dict)


_layouts: OrderedDict[str, dict] = OrderedDict()
_layouts_lock = threading.Lock()


def _layout(spec: dict, width: int, height: int) -> dict:
    key = _digest({"v": graphics.ENGINE_VERSION, "spec": spec, "w": width, "h": height})
    with _layouts_lock:
        hit = _layouts.get(key)
        if hit is not None:
            _layouts.move_to_end(key)
            return hit
    lay = graphics.element_layout(spec, width, height) if spec.get("kind") == "graphic" else graphics.layout(spec, width, height)
    with _layouts_lock:
        _layouts[key] = lay
        while len(_layouts) > MAX_LAYOUTS:
            _layouts.popitem(last=False)
    return lay


def text_spec(item: dict) -> dict:
    """What sets a drawn text item's pixels (its place included); its timing is not part of it."""
    return {"kind": "text", "text": item.get("text") or "", "style": item["look_style"],
            "font_size": int(item.get("font_size") or 0), "align": item.get("align") or "center",
            "text_kind": item.get("style") or "caption", "position": item.get("placed")}


def graphic_spec(item: dict, width: int, height: int) -> dict:
    """What sets a graphic element's pixels."""
    out = {"kind": "graphic", "element": item["element"], "style": item.get("look_style"),
           "font_size": int(item.get("font_size") or 0), "frame": [int(width), int(height)],
           "seed": item["id"] if item["element"].get("hand") else ""}
    return out


def _graphics_spec(spec: dict) -> dict:
    if spec.get("kind") == "graphic":
        return spec
    out = {"text": spec["text"], "style": spec["style"], "font_size": spec["font_size"], "align": spec["align"],
           "kind": spec["text_kind"], "position": spec["position"]}
    if spec.get("anim"):
        out["anim"] = spec["anim"]
    return out


def _frame_spec(base: dict, vals: dict, units: list | None) -> dict:
    """The spec of one frame: the item's, with the values that change over time at that frame."""
    if not vals and units is None:
        return base
    if base.get("kind") == "graphic":
        anim = {k: v for k, v in vals.items() if k in ("draw", "progress", "word", "blur", "counted", "t", "reveal", "by")}
        if "reveal" not in anim:
            anim.pop("by", None)
        return dict(base, anim=anim) if anim else base
    style = dict(base["style"])
    if "tracking" in vals:
        style["tracking"] = int(round(vals["tracking"]))
    if "color" in vals and vals["color"] != looks.first_color(base["style"]["fill"]):
        style["fill"] = vals["color"]
    anim = {}
    if vals.get("blur", 0.0) > 0:
        anim["blur"] = vals["blur"]
    if vals.get("draw", 1.0) < 1.0:
        anim["draw"] = vals["draw"]
    by = vals.get("by")
    if units is not None and any(u < 1.0 for u in units):
        anim["by"] = by or "words"
        anim["units"] = units
    elif by and vals.get("reveal", 1.0) < 1.0:
        anim["by"] = by
        anim["reveal"] = vals["reveal"]
    out = dict(base, style=style)
    if anim:
        out["anim"] = anim
    return out


def _union(rects: list[dict], grow: float, width: int, height: int) -> dict:
    x0 = math.floor(max(0.0, min(r["x"] for r in rects) - grow))
    y0 = math.floor(max(0.0, min(r["y"] for r in rects) - grow))
    x1 = math.ceil(min(float(width), max(r["x"] + r["w"] for r in rects) + grow))
    y1 = math.ceil(min(float(height), max(r["y"] + r["h"] for r in rects) + grow))
    return {"x": x0, "y": y0, "w": max(1, x1 - x0), "h": max(1, y1 - y0)}


def plan_item(item: dict, width: int, height: int, fps: float = 24.0) -> list[Job]:
    """Lay out one drawn item, set what the player and exporter read on it, and return its frames' jobs.

    Sets ``item["frames"]``: ``rect`` (where every frame goes, in output pixels), ``full`` and ``low``
    (a key per frame), and ``at`` (when each frame starts, in seconds from the item's start).
    An item whose drawing does not change over time is one frame. Also sets ``item["image"]["bbox"]``
    and ``item["position"]`` to where the words landed.
    """
    graphic = item.get("kind") == "graphic"
    base = graphic_spec(item, width, height) if graphic else text_spec(item)
    gbase = _graphics_spec(base)
    lay0 = _layout(gbase, width, height)
    start, dur = float(item.get("start") or 0.0), float(item.get("duration") or 0.0)
    m = item.get("motion") or None
    changing = motion.draws(m)
    times = (m or {}).get("times")
    word_times = item["element"]["times"] if graphic and item["element"]["type"] == "captions" else None
    spans: list[tuple[int, dict, list | None]] = []  # (first frame, values, units)
    program_rate = item["element"]["rate"] if graphic and item["element"]["type"] == "program" and item["element"]["moving"] else None
    if changing or times or word_times or program_rate:
        n = max(1, round(dur * fps))
        st = base.get("style") or {"tracking": 0, "fill": "#FFFFFF"}
        defaults = {"tracking": float(st["tracking"]), "color": looks.first_color(st["fill"])}
        by = (m or {}).get("by")
        count = graphics.unit_count(gbase, lay0, "words") if times and not graphic else 0
        typing_units = graphics.unit_count(gbase, lay0, "letters") if by == "typewriter" and not graphic else 0
        last = None
        for k in range(n):
            t = k / fps
            vals = motion.values(m, t, dur, changing, defaults)
            vals = {p: v for p, v in vals.items() if v != defaults.get(p, motion.DEFAULTS.get(p))}
            if by and "reveal" in vals:
                vals["by"] = by
                if by == "typewriter":
                    # Typing shows whole letters: frames between two letters are the same frame.
                    letters = typing_units or 1
                    vals["reveal"] = round(round(vals["reveal"] * letters) / letters, 4)
                    if vals["reveal"] >= 1.0:
                        del vals["reveal"], vals["by"]
            if graphic and item["element"]["type"] == "counter" and "progress" in changing:
                # A counter's frames are the numbers it shows, not every step between them.
                vals["counted"] = graphics.counter_text(item["element"], vals.pop("progress", 1.0))
            if program_rate:
                # A moving drawing of one's own is drawn again at its own rate, t the seconds since it began.
                vals["t"] = round(math.floor(t * program_rate + 1e-6) / program_rate, 4)
            if word_times:
                word = graphics.caption_word(item["element"], t)
                if word is not None:
                    vals["word"] = word
            units = [round(motion.timed_progress(t, times, i), 3) for i in range(count)] if times and not graphic else None
            if units is not None and all(u >= 1.0 for u in units):
                units = None
            sig = (tuple(sorted(vals.items())), tuple(units) if units else None)
            if sig != last:
                spans.append((k, vals, units))
                last = sig
    else:
        spans.append((0, {}, None))
    specs = [_frame_spec(base, vals, units) for _, vals, units in spans]
    lays = [_layout(_graphics_spec(sp), width, height) for sp in specs]
    size = float(base["font_size"] or 0) or float(min(width, height)) * 0.05
    grow = 0.0
    for sp in specs:
        a = sp.get("anim") or {}
        grow = max(grow, a.get("blur", 0.0) * size * 3, 0.3 * size if (a.get("by") in ("letters", "words")) else 0.0)
    rect = _union([ly["rect"] for ly in lays], grow, width, height) if (len(lays) > 1 or grow) else lays[0]["rect"]
    low = low_scale(width, height)
    jobs: list[Job] = []
    full_keys, low_keys, at = [], [], []
    for n_, ((k, _, _), sp, ly) in enumerate(zip(spans, specs, lays)):
        ly = dict(ly, rect=rect)
        t0 = start + k / fps
        t1 = start + (spans[n_ + 1][0] / fps if n_ + 1 < len(spans) else dur)
        fk = frame_key(sp, rect, 1.0)
        full_keys.append(fk)
        at.append(round(k / fps, 6))
        if low is not None:
            lk = frame_key(sp, rect, low)
            low_keys.append(lk)
            jobs.append(Job(lk, sp, ly, low, True, [(t0, t1)]))
        jobs.append(Job(fk, sp, ly, 1.0, False, [(t0, t1)]))
    words = lay0["words"]
    if word_times:
        # Every group of captions fits in it, so it holds still while they change.
        shown = [ly["words"] for ly in lays if ly["words"]["w"] > 0] or [words]
        x0, y0 = min(b["x"] for b in shown), min(b["y"] for b in shown)
        words = {"x": x0, "y": y0, "w": max(b["x"] + b["w"] for b in shown) - x0, "h": max(b["y"] + b["h"] for b in shown) - y0}
    item["frames"] = {"rect": dict(rect), "full": full_keys, "low": low_keys or None, "at": at, "low_scale": low,
                      "moves": motion.moves(m)}
    item["image"] = {"key": None, "width": width, "height": height,
                     "bbox": {k: round(float(words[k]), 2) for k in ("x", "y", "w", "h")}}
    item["position"] = [round((words["x"] + words["w"] / 2) / width, 4), round((words["y"] + words["h"] / 2) / height, 4)]
    return jobs


def plan_timeline(timeline: dict) -> list[Job]:
    """Plan every drawn item of a timeline, register its frames and set ``timeline["frames_token"]``."""
    width, height = int(timeline["width"]), int(timeline["height"])
    jobs: list[Job] = []
    for track in timeline.get("tracks") or []:
        for item in track.get("items") or []:
            if item.get("kind") in ("text", "graphic") and item.get("draw") == "doodla":
                jobs += plan_item(item, width, height, float(timeline.get("fps") or 24.0))
    if jobs:
        timeline["frames_token"] = renderer().register(jobs)
    return jobs


# ---- drawing -------------------------------------------------------------------------------------

class Renderer:
    def __init__(self, store: Store, workers: int | None = None):
        self.store = store
        self.workers = workers or max(1, min(6, (os.cpu_count() or 2) // 2))
        self._jobs: dict[str, Job] = {}
        self._heap: list = []
        self._seq = itertools.count()
        self._prio: dict[str, tuple] = {}
        self._running: set[str] = set()
        self._failed: dict[str, str] = {}
        self._plans: OrderedDict[str, Plan] = OrderedDict()
        self._lock = threading.Condition()
        self._threads: list[threading.Thread] = []
        self._picked: tuple = (0, 0.0)  # the priority of the job _next returned last (read under the lock)
        # Frames taken along with another frame of their drawing, not drawn yet: a scrub may still take one
        # to draw alone, at once (the batch writes the same pixels again later).
        self._claimed: set[str] = set()
        self.timings: list[tuple[str, float, float]] = []  # (key, scale, ms), the last few hundred

    # -- what is wanted

    def register(self, jobs: list[Job], playhead: float = 0.0) -> str:
        keys = list(dict.fromkeys(j.key for j in jobs))
        token = hashlib.sha256("|".join(keys).encode()).hexdigest()[:24]
        with self._lock:
            plan = self._plans.get(token)
            if plan is None:
                plan = Plan(token, keys)
                self._plans[token] = plan
                while len(self._plans) > MAX_PLANS:
                    self._plans.popitem(last=False)
            else:
                self._plans.move_to_end(token)
            for j in jobs:
                have = self._jobs.get(j.key)
                if have is None:
                    self._jobs[j.key] = j
                else:
                    have.spans = sorted(set(have.spans) | set(j.spans))
            for k in keys:
                if k not in plan.done_set and self.store.has(k):
                    self._mark_done(plan, k)
            if len(self._jobs) > MAX_JOBS:
                # Forget what no timeline still being edited names; drawn frames stay on disk.
                wanted = {k for p in self._plans.values() for k in p.keys} | self._running
                self._jobs = {k: j for k, j in self._jobs.items() if k in wanted}
                self._failed = {k: e for k, e in self._failed.items() if k in wanted}
            self._prioritize(plan, playhead, None)
            self._start()
        return token

    def _mark_done(self, plan: Plan, key: str) -> None:
        if key not in plan.done_set:
            plan.done_set.add(key)
            plan.done.append(key)

    def _priority(self, job: Job, t: float, exact: float | None) -> tuple:
        d = min((0.0 if a <= t < b else min(abs(t - a), abs(t - b))) for a, b in job.spans) if job.spans else 1e9
        if exact is not None and any(a <= exact < b for a, b in job.spans):
            return (-2 if job.low else -1, 0.0)
        near = d <= NEAR
        band = (0 if job.low else 1) if near else (2 if job.low else 3)
        return (band, d)

    def _prioritize(self, plan: Plan, t: float, exact: float | None) -> None:
        for k in plan.keys:
            if k in plan.done_set or k in self._failed:
                continue
            job = self._jobs.get(k)
            if job is None:
                continue
            if k in self._running and not (k in self._claimed and exact is not None
                                           and any(a <= exact < b for a, b in job.spans)):
                # A frame an earlier scrub took from its batch, not drawn yet, goes back to the batch it was in
                # once the scrub goes to another frame; while the playhead stays on it, it stays first.
                here = exact if exact is not None else t
                if k in self._claimed and not any(a <= here < b for a, b in job.spans):
                    self._prio.pop(k, None)
                continue
            pr = self._priority(job, t, exact)
            if self._prio.get(k) != pr:
                self._prio[k] = pr
                heapq.heappush(self._heap, (pr, next(self._seq), k))
        self._lock.notify_all()

    def focus(self, token: str, t: float, exact: bool = False) -> bool:
        """Draw what is near `t` first; with `exact`, the frames at `t` before anything else."""
        with self._lock:
            plan = self._plans.get(token)
            if plan is None:
                return False
            self._prioritize(plan, float(t), float(t) if exact else None)
            return True

    def status(self, token: str, since: int = 0) -> dict | None:
        with self._lock:
            plan = self._plans.get(token)
            if plan is None:
                return None
            # Frames another plan finished (or that were evicted and drawn again) count here too.
            for k in plan.keys:
                if k not in plan.done_set and k not in self._running and self.store.has(k) and k not in self._prio:
                    self._mark_done(plan, k)
                if k in self._failed and self.store.has(k):
                    del self._failed[k]  # another attempt drew it
            since = max(0, int(since))
            return {"ready": plan.done[since:], "next": len(plan.done), "total": len(plan.keys),
                    "failed": [k for k in plan.keys if k in self._failed]}

    def wait(self, keys: list[str], timeout: float = 600.0) -> None:
        """Draw `keys` before anything else and return once they are all on disk."""
        deadline = time.monotonic() + timeout
        with self._lock:
            for k in keys:
                job = self._jobs.get(k)
                if job is None and not self.store.has(k):
                    raise KeyError(k)
                if job is not None and not self.store.has(k) and k not in self._running:
                    self._failed.pop(k, None)
                    pr = (-3, 0.0)
                    self._prio[k] = pr
                    heapq.heappush(self._heap, (pr, next(self._seq), k))
            self._start()
            self._lock.notify_all()
            while True:
                missing = [k for k in keys if not self.store.has(k)]
                if not missing:
                    return
                for k in missing:
                    # One that went (the folder made room) while waiting is drawn again, first.
                    if k not in self._prio and k not in self._running and k not in self._failed and k in self._jobs:
                        self._prio[k] = (-3, 0.0)
                        heapq.heappush(self._heap, ((-3, 0.0), next(self._seq), k))
                        self._start()
                        self._lock.notify_all()
                bad = [k for k in missing if k in self._failed]
                if bad:
                    raise RuntimeError(self._failed[bad[0]])
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"{len(missing)} frames were not drawn in time")
                self._lock.wait(min(left, 0.5))

    # -- the pool

    def _start(self) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        while len(self._threads) < self.workers:
            t = threading.Thread(target=self._work, name=f"video-frames-{len(self._threads)}", daemon=True)
            self._threads.append(t)
            t.start()

    def _next(self) -> Job | None:
        while self._heap:
            pr, _, k = heapq.heappop(self._heap)
            if self._prio.get(k) != pr or (k in self._running and k not in self._claimed):
                continue
            self._claimed.discard(k)
            del self._prio[k]
            if self.store.has(k):
                self._finish(k)
                continue
            job = self._jobs.get(k)
            if job is not None:
                self._picked = pr
                return job
        return None

    def _companions(self, job: Job, exact: bool) -> list[Job]:
        """Frames of the same drawing waiting to be drawn, nearest in time to `job` first (later ones before
        earlier ones: playback goes forward), taken off the queue to be drawn with it."""
        t0 = job.spans[0][0] if job.spans else 0.0
        near = []
        for k in self._prio:
            j = self._jobs.get(k)
            if j is not None and j.batch == job.batch and k not in self._running and j.spans:
                d = j.spans[0][0] - t0
                near.append((d if d >= 0 else -4 * d, k, j))
        near.sort(key=lambda x: (x[0], x[1]))
        # Shared out among the threads, so all of them draw while there are frames for all of them.
        if exact:
            return []
        W, H = job.spec["frame"]
        share = math.ceil((len(near) + 1) / self.workers)
        limit = min(PROGRAM_BATCH, share, graphics.program_batch_limit(job.spec["element"], job.scale, W, H)) - 1
        if limit <= 0:
            return []
        out = []
        for _, k, j in near[:limit]:
            if self.store.has(k):
                continue
            del self._prio[k]
            self._running.add(k)
            self._claimed.add(k)
            out.append(j)
        return out

    def _finish(self, key: str) -> None:
        for plan in self._plans.values():
            if key in plan.keys:
                self._mark_done(plan, key)

    def _work(self) -> None:
        while True:
            with self._lock:
                job = self._next()
                while job is None:
                    self._lock.wait(30.0)
                    job = self._next()
                    if job is None and not self._heap:
                        # Idle a while: let the thread go; the next request starts another.
                        if not self._prio:
                            self._threads = [t for t in self._threads if t is not threading.current_thread()]
                            return
                self._running.add(job.key)
                batch = [job] + (self._companions(job, self._picked[0] in (-2, -1)) if job.batch else [])
            t0 = time.perf_counter()
            error = None
            if len(batch) > 1:
                W, H = job.spec["frame"]
                told: set[int] = set()

                def published(i, err, batch=batch, told=told, t0=t0):
                    told.add(i)
                    self._published(batch[i], err and f"{type(err).__name__}: {err}", t0)

                try:
                    graphics.draw_program_frames([(j.spec, j.lay, j.scale, self.store.path(j.key)) for j in batch],
                                                 W, H, published)
                except Exception as exc:  # whatever was not told yet failed with it
                    for i in range(len(batch)):
                        if i not in told:
                            published(i, exc)
                continue
            try:
                if job.spec.get("kind") == "graphic":
                    W, H = job.spec["frame"]
                    graphics.draw_element(job.spec, job.lay, job.scale, self.store.path(job.key), W, H)
                else:
                    graphics.draw(_graphics_spec(job.spec), job.lay, job.scale, self.store.path(job.key))
            except Exception as exc:  # a frame that cannot be drawn is reported, never retried in a loop
                error = f"{type(exc).__name__}: {exc}"
            self._published(job, error, t0)

    def _published(self, job: Job, error: str | None, t0: float) -> None:
        """One frame is drawn (or failed): the editor may show it at once. It fails only when no attempt at it
        drew it (a scrub may have drawn alone a frame its batch then failed on, or the other way round)."""
        ms = (time.perf_counter() - t0) * 1000
        with self._lock:
            self._running.discard(job.key)
            self._claimed.discard(job.key)
            if error and not self.store.has(job.key):
                self._failed[job.key] = error
            else:
                self._failed.pop(job.key, None)
                self._finish(job.key)
                self.timings.append((job.key, job.scale, ms))
                del self.timings[:-400]
            self._lock.notify_all()
        if not error:
            self.store.wrote()


_renderer: Renderer | None = None
_renderer_lock = threading.Lock()


def cache_dir() -> Path:
    import app_dirs

    path = Path(app_dirs.get_cache_dir()) / "video-frames"
    path.mkdir(parents=True, exist_ok=True)
    return path


def renderer() -> Renderer:
    global _renderer
    with _renderer_lock:
        if _renderer is None:
            _renderer = Renderer(Store(cache_dir()))
        return _renderer


def use_renderer(r: Renderer | None) -> None:
    """For tests: draw into another folder."""
    global _renderer
    with _renderer_lock:
        _renderer = r


def frame_path(key: str) -> Path:
    return renderer().store.path(key)


def ensure_full(timeline: dict, timeout: float = 600.0) -> None:
    """Every full-size frame of the timeline's drawn items, on disk (for export)."""
    keys: list[str] = []
    for track in timeline.get("tracks") or []:
        for item in track.get("items") or []:
            fr = item.get("frames")
            if fr and float(item.get("duration") or 0) > 0:
                keys += [k for k in fr.get("full") or [] if k]
    if not keys:
        return
    r = renderer()
    missing = [k for k in dict.fromkeys(keys) if not r.store.has(k)]
    if missing:
        try:
            r.wait(missing, timeout)
        except KeyError:
            # Planned in another process run (or forgotten): plan again here.
            plan_timeline(timeline)
            r.wait([k for k in missing if not r.store.has(k)], timeout)
    for k in keys:
        r.store.touch(k)


# ---- export of elements that move or change ------------------------------------------------------

def transform_at(item: dict, t: float, width: int, height: int) -> dict:
    """What the compositor does to a drawn item `t` seconds into it: shift (pixels), rotation, scale, opacity."""
    m = item.get("motion") or None
    dur = float(item.get("duration") or 0.0)
    v = motion.values(m, t, dur, motion.MOVED)
    return {"dx": v["x"] * width, "dy": v["y"] * height, "rotation": v["rotation"], "scale": v["scale"],
            "opacity": max(0.0, min(1.0, v["opacity"]))}


def origin_of(item: dict) -> tuple[float, float]:
    """The point an item turns and grows about: the middle of its words, in output pixels."""
    b = (item.get("image") or {}).get("bbox") or item["frames"]["rect"]
    return float(b["x"]) + float(b["w"]) / 2, float(b["y"]) + float(b["h"]) / 2


def _corners(rect: dict, tr: dict, o: tuple[float, float]) -> list[tuple[float, float]]:
    th = math.radians(tr["rotation"])
    c, s = math.cos(th) * tr["scale"], math.sin(th) * tr["scale"]
    out = []
    for x, y in ((rect["x"], rect["y"]), (rect["x"] + rect["w"], rect["y"]), (rect["x"], rect["y"] + rect["h"]),
                 (rect["x"] + rect["w"], rect["y"] + rect["h"])):
        px, py = x - o[0], y - o[1]
        out.append((o[0] + tr["dx"] + c * px - s * py, o[1] + tr["dy"] + s * px + c * py))
    return out


def composite(src: Path, rect: dict, out_rect: dict, tr: dict, o: tuple[float, float], path: Path,
              loaded: dict | None = None) -> None:
    """A frame moved the way the player moves it (CSS: translate, rotate, scale about `o`), into `out_rect`.

    `loaded` keeps source frames read already, so a still element that moves is read once per export.
    """
    graphics.moved_frame(src, rect, out_rect, tr, o, path, loaded)


def _frame_at(fr: dict, dt: float) -> int:
    at = fr["at"]
    lo, hi = 0, len(at) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if at[mid] <= dt + 1e-6:
            lo = mid
        else:
            hi = mid - 1
    return lo


def still(item: dict, out_dir: Path) -> Path:
    """The one frame of a still element, linked into `out_dir`, so making room in the cache cannot take it mid-export."""
    key = item["frames"]["full"][0]
    return _link(renderer().store.path(key), Path(out_dir) / "still" / f"{key}.png")


def _link(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)
    return dst


def sequence(item: dict, width: int, height: int, fps: float, out_dir: Path) -> dict | None:
    """For an item that moves or changes: a numbered run of pictures, one per frame, in `out_dir` (the export's
    own folder, gone with it), and where it goes.

    Returns None for an item that is one still frame (the exporter loops that one). Sets nothing on
    the item. Frames must be drawn already (``ensure_full``).
    """
    fr = item.get("frames") or {}
    if not fr or (len(fr.get("full") or []) <= 1 and not fr.get("moves")):
        return None
    store = renderer().store
    dur = float(item.get("duration") or 0.0)
    n = max(1, round(dur * fps))
    rect = fr["rect"]
    o = origin_of(item)
    trs = [transform_at(item, k / fps, width, height) if fr.get("moves") else None for k in range(n)]
    if fr.get("moves"):
        pts = [p for tr in trs for p in _corners(rect, tr, o)]
        x0 = math.floor(max(0.0, min(p[0] for p in pts)))
        y0 = math.floor(max(0.0, min(p[1] for p in pts)))
        x1 = math.ceil(min(float(width), max(p[0] for p in pts)))
        y1 = math.ceil(min(float(height), max(p[1] for p in pts)))
        out_rect = {"x": x0, "y": y0, "w": max(2, x1 - x0), "h": max(2, y1 - y0)}
    else:
        out_rect = dict(rect)
    files = []
    blank = None
    loaded: dict = {}
    for k in range(n):
        key = fr["full"][_frame_at(fr, k / fps)]
        if trs[k] is None:
            files.append(store.path(key))
            continue
        tr = trs[k]
        ident = abs(tr["dx"]) < 1e-6 and abs(tr["dy"]) < 1e-6 and abs(tr["rotation"]) < 1e-6 and abs(tr["scale"] - 1) < 1e-6 \
            and tr["opacity"] >= 1.0 and out_rect == rect
        if ident:
            files.append(store.path(key))
            continue
        tr_r = {k2: round(v, 4) for k2, v in tr.items()}
        if tr_r["opacity"] <= 0 or tr_r["scale"] <= 0:
            if blank is None:
                blank = store.path(_digest({"blank": out_rect}))
                if not blank.is_file():
                    from PIL import Image

                    blank.parent.mkdir(parents=True, exist_ok=True)
                    Image.new("RGBA", (out_rect["w"], out_rect["h"]), (0, 0, 0, 0)).save(blank)
            files.append(blank)
            continue
        ck = _digest({"v": graphics.ENGINE_VERSION, "src": key, "tr": tr_r, "rect": rect, "out": out_rect, "o": [round(o[0], 3), round(o[1], 3)]})
        cp = store.path(ck)
        if not cp.is_file():
            composite(store.path(key), rect, out_rect, tr_r, o, cp, loaded)
        files.append(cp)
    # A numbered run of pictures, one per frame, read at the video's rate: exactly one picture per frame.
    folder = Path(out_dir) / "seq" / item["id"].replace("/", "_")
    for k, f in enumerate(files):
        _link(f, folder / f"{k:06d}.png")
    return {"pattern": str(folder / "%06d.png"), "rect": out_rect, "frames": n}
