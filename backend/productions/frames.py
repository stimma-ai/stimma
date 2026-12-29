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
  the queue. doodla does its work without holding the GIL, so threads draw in parallel.

The editor asks how far along a timeline's frames are with its ``token`` (``status``); the player
shows what is ready and a thin bar for what is not.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from productions import graphics

LOW_LONG_EDGE = 960
NEAR = 4.0                      # seconds around the playhead drawn before the rest
MAX_BYTES = 3 * 1024 ** 3       # the folder's limit
EVICT_EVERY = 200               # frames written between checks of the folder's size
MAX_PLANS = 64
MAX_LAYOUTS = 512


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
    lay = graphics.layout(spec, width, height)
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


def _graphics_spec(spec: dict) -> dict:
    return {"text": spec["text"], "style": spec["style"], "font_size": spec["font_size"], "align": spec["align"],
            "kind": spec["text_kind"], "position": spec["position"]}


def plan_item(item: dict, width: int, height: int) -> list[Job]:
    """Lay out one drawn item, set what the player and exporter read on it, and return its frames' jobs.

    Sets ``item["frames"]``: ``rect`` (where the frames go, in output pixels), ``full`` and ``low``
    (a key per frame), and ``at`` (when each frame starts, in seconds from the item's start).
    Also sets ``item["image"]["bbox"]`` and ``item["position"]`` to where the words landed.
    """
    spec = text_spec(item)
    lay = _layout(_graphics_spec(spec), width, height)
    rect = lay["rect"]
    words = lay["words"]
    low = low_scale(width, height)
    start, dur = float(item.get("start") or 0.0), float(item.get("duration") or 0.0)
    full_key = frame_key(spec, rect, 1.0)
    jobs = [Job(full_key, spec, lay, 1.0, False, [(start, start + dur)])]
    low_key = None
    if low is not None:
        low_key = frame_key(spec, rect, low)
        jobs.insert(0, Job(low_key, spec, lay, low, True, [(start, start + dur)]))
    item["frames"] = {"rect": dict(rect), "full": [full_key], "low": [low_key] if low_key else None, "at": [0.0],
                      "low_scale": low}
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
            if item.get("kind") == "text" and item.get("draw") == "doodla":
                jobs += plan_item(item, width, height)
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
            if k in plan.done_set or k in self._running or k in self._failed:
                continue
            job = self._jobs.get(k)
            if job is None:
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
            if self._prio.get(k) != pr or k in self._running:
                continue
            del self._prio[k]
            if self.store.has(k):
                self._finish(k)
                continue
            job = self._jobs.get(k)
            if job is not None:
                return job
        return None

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
            t0 = time.perf_counter()
            error = None
            try:
                graphics.draw(_graphics_spec(job.spec), job.lay, job.scale, self.store.path(job.key))
            except Exception as exc:  # a frame that cannot be drawn is reported, never retried in a loop
                error = f"{type(exc).__name__}: {exc}"
            ms = (time.perf_counter() - t0) * 1000
            with self._lock:
                self._running.discard(job.key)
                if error:
                    self._failed[job.key] = error
                else:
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
