"""A slot's pool of variants: stored per profile, drawn least-used first, topped up in the background.

The writer (variants.py) writes a slot's variants; this module keeps them and draws from them
with no model call:

- The store. One append-only JSONL file per pool, one line per writer call that kept anything
  (`{"batch", "role", "variants": [{"text", "seeds"}], ...}`), and the pool's use counts beside
  it. A pool is keyed by the model, the slot's words, the line its reading was made in and the
  prompt's notes (pool_key): the context the quiet re-read uses, never the whole prompt; an edit
  elsewhere that the quiet re-read says changes the scene adds a mark of it.
- Drawing. Per image, per slot: left out, as written, a fixed (replayed) text, the variants the
  user pinned, the variants whose seeds match the seeds the user picked, else any variant; each
  time the least-used one, ties broken by the draw's seeded RNG. A slot with no pool yet goes in
  as its own words. Never an error and never nothing to draw.
- Writing. Each pool has one chat session (variants.Session), stored beside it
  (`<key>.session.json`), and every write is one or more turns of it: the first pool, a
  background top-up (after a counted draw, when 80% of what the slot draws from has been drawn
  this round), "More like these" (awaited) and a batch for seeds the user picked. A pool runs one
  turn at a time, the most urgent waiting one next (what someone waits for, then first writes,
  then top-ups), so a turn someone waits for never opens a second, blind conversation. Slots run
  side by side under a cap of STREAMS streams per profile, every slot's first turn ahead of any
  slot's later ones. Each variant is stored the moment its object closes in the stream. A slot not
  about a person whose seeds are still narrowed opens its session with one unseeded turn (role
  "early"); the seeded turns that follow continue that log, and it counts toward its pool.

A failed write is never stored: the slot stands as written and the next prepare that starts
work asks again.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import heapq
import itertools
import json
import math
import random
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.logging import get_logger
from prompt_programs.store import MAX_ROOT_CACHES
import llm_threads
from prompt_programs.variants import (
    AGE, CUT, DEFAULT_VARIETY, EMPTY, HAVE_SHOWN, MIN_POOL, MORE_TURNS, TOPUP, TURN, VARIANTS_VERSION, Ask, Pins, Seeds,
    Session, Slot, Turn, age_stages, age_years, ask_writer, clamp_variety, draw_seeds, first_turn, fork_first_turn,
    fork_more_turn, more_turn,
    reply_text, retry_note, split, stages_of, variety_bucket, variety_mark, write_turn, year_ages,
)

log = get_logger(__name__)

POOL_VERSION = "pool-5"   # pool-5: keyed by quantized variety bucket (variants.variety_mark) and stores per-variant typicality metadata. pool-4: the pool check is gone (its LLM call per written batch cost more than the broken draws it saved); no check version in the key. pool-3: keyed by the pool check's version (pool_check.CHECK_VERSION): every pool is checked. pool-2: keyed by the minors rules' marks for the whole prompt (seeding.young_marks)
TOPUP_AT = 0.8      # share of what a slot draws from drawn this round that starts a top-up
MAX_POOL = 300      # a pool this big stops topping up and cycles least-used
RETRY_AFTER = 120.0 # seconds a failed first write stands as written before a prepare or poll asks again
MIN_MATCH = 8       # picked seeds that match fewer variants than this write more that match, at once
STREAMS = 6         # writer streams in flight per profile, one per pool at most. Measured on local
                    # models, four new slots each streaming turns of 10 show every slot's first variant
                    # in 1.4-2.9 s and fill all four in 32-33 s; every slot's first turn goes first.
URGENT_STREAMS = 2  # streams a pick or More like these may run beyond STREAMS, so it never queues behind first writes
GATE_SETTLE = 0.01  # seconds turns arriving together are gathered before any is granted, so the first
                    # turn of every slot a prepare starts goes ahead of any one slot's later turns
YIELD_POLL = 0.25   # seconds between looks while a background top-up gives way to a prepare
SEEDS_KEPT = 500    # draws with an explicit draw seed remembered per prompt
VARIANT_POOLS_CACHE_MAX = 512
SEEDS_CACHE_MAX = 512
PRESCORE_QUARANTINE_CUT = 0.80   # background pre-score p_broken above this soft-quarantines a variant
AUTO_QUARANTINE_REJECTIONS = 2   # broken rejections across draws that auto-quarantine a variant
QUARANTINE_MIN_POOL = 2          # minimum active variants kept drawable when soft-quarantining


def pool_key(model: Optional[str], words: str, marked: str, notes: Sequence[str], minor: Sequence[str] = (),
             scene: str = "", place: str = "", mode: str = "", elements: str = "",
             variety: Optional[float] = None) -> str:
    """A pool's key: the model, the slot's words, the line its reading was made in (marked) and
    the prompt's notes; a slot's minors marks (`minor`: seeding.young_marks, a child's ages and
    the youngest stage of a young prompt) key a pool of their own, and so does a slot
    read again because an edit elsewhere changed the scene (`scene`, reader.scene_mark), and a
    person whose place context differs (`place`, places.mark: "JP@prompt", "FR@default"), and a
    slot whose way of varying the user chose (`mode`: "one", flesh it out; "kind", vary it), and one
    written under the tool's attached elements (`elements`: a hash of what the writer is told), and
    a non-default quantized variety bucket (`variety`: variants.variety_mark)."""
    parts: Dict[str, Any] = {"v": POOL_VERSION, "writer": VARIANTS_VERSION, "model": model,
                             "words": words, "marked": marked, "notes": list(notes)}
    if minor:
        parts["minor"] = sorted(minor)
    if scene:
        parts["scene"] = scene
    if place:
        parts["place"] = place
    if mode:
        parts["mode"] = mode
    if elements:
        parts["elements"] = elements
    vm = variety_mark(variety)
    if vm:
        parts["variety"] = vm
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _norm(text: str) -> str:
    return " ".join(str(text).split()).lower()


# --------------------------------------------------------------------------- the store

def _empty_judge_meta() -> Dict[str, Any]:
    return {"scores": {}, "quarantined": {}, "rejections": {}}


@dataclass
class _PoolState:
    batches: List[Dict[str, Any]] = field(default_factory=list)
    session: Dict[str, Any] = field(default_factory=dict)
    removed: List[str] = field(default_factory=list)
    uses: Dict[str, int] = field(default_factory=dict)
    judge: Dict[str, Any] = field(default_factory=_empty_judge_meta)


class _VariantRootState:
    def __init__(self, max_pools: int, max_seeds: int):
        self.max_pools = max_pools
        self.max_seeds = max_seeds
        self.lock = threading.RLock()
        self.pools: "OrderedDict[str, _PoolState]" = OrderedDict()
        self.seeds: "OrderedDict[str, Dict[str, Dict[str, str]]]" = OrderedDict()


_VARIANT_ROOTS_LOCK = threading.RLock()
_VARIANT_ROOTS: "OrderedDict[str, _VariantRootState]" = OrderedDict()
_LIVE_VARIANT_ROOTS: "weakref.WeakValueDictionary[str, _VariantRootState]" = weakref.WeakValueDictionary()
_LIVE_WRITERS: "weakref.WeakValueDictionary[str, Any]" = weakref.WeakValueDictionary()


def _touch_lru(cache: dict, key: str) -> None:
    """Move ``key`` to the MRU end of an OrderedDict or plain dict."""
    if key not in cache:
        return
    if isinstance(cache, OrderedDict):
        cache.move_to_end(key)
    else:
        cache[key] = cache.pop(key)


def _is_root_active_locked(key: str) -> bool:
    writer = _writers.get(key) or _LIVE_WRITERS.get(key)
    return writer is not None and writer.is_active()


def _evict_idle_roots_locked(protect: Optional[str] = None) -> None:
    """Evict oldest idle roots together across _VARIANT_ROOTS, _stores, and _writers
    once caches exceed MAX_ROOT_CACHES. Roots with active PoolWriter work (or the
    root currently being acquired) stay registered until their work drains."""
    while len(_VARIANT_ROOTS) > MAX_ROOT_CACHES:
        victim = next(
            (k for k in _VARIANT_ROOTS if k != protect and not _is_root_active_locked(k)),
            None,
        )
        if victim is None:
            break
        _VARIANT_ROOTS.pop(victim, None)
        _stores.pop(victim, None)
        _writers.pop(victim, None)
    while len(_stores) > MAX_ROOT_CACHES:
        victim = next(
            (k for k in _stores if k != protect and not _is_root_active_locked(k)),
            None,
        )
        if victim is None:
            break
        _stores.pop(victim, None)
        _writers.pop(victim, None)
        _VARIANT_ROOTS.pop(victim, None)
    while len(_writers) > MAX_ROOT_CACHES:
        victim = next(
            (k for k in _writers if k != protect and not _is_root_active_locked(k)),
            None,
        )
        if victim is None:
            break
        _writers.pop(victim, None)
        _stores.pop(victim, None)
        _VARIANT_ROOTS.pop(victim, None)


def _evict_idle_roots() -> None:
    with _VARIANT_ROOTS_LOCK:
        _evict_idle_roots_locked()


def _variant_root_state(root: Path, max_pools: int, max_seeds: int) -> _VariantRootState:
    key = str(root)
    with _VARIANT_ROOTS_LOCK:
        state = _VARIANT_ROOTS.get(key)
        if state is None:
            live = _LIVE_VARIANT_ROOTS.get(key)
            if live is not None and live.max_pools == max_pools and live.max_seeds == max_seeds:
                state = live
                _VARIANT_ROOTS[key] = state
        if state is None or state.max_pools != max_pools or state.max_seeds != max_seeds:
            state = _VariantRootState(max_pools, max_seeds)
            _VARIANT_ROOTS[key] = state
        _LIVE_VARIANT_ROOTS[key] = state
        _touch_lru(_VARIANT_ROOTS, key)
        _evict_idle_roots_locked(protect=key)
        return state


class VariantStore:
    """Bounded in-memory LRU store for variant pools, sessions, removals, use counts,
    seeds, and local judge metadata (zero disk writes)."""

    def __init__(
        self,
        root: Path,
        profile_id: Optional[str] = None,
        *,
        max_pools: int = VARIANT_POOLS_CACHE_MAX,
        max_seeds: int = SEEDS_CACHE_MAX,
    ):
        self.root = Path(root)
        self.profile_id = profile_id
        self._state = _variant_root_state(self.root, max_pools, max_seeds)
        self._lock = self._state.lock

    def _notify_pool_changed(self, key: str) -> None:
        from prompt_programs.events import pool_changed
        if self.profile_id is not None:
            pool_changed(key, self.profile_id)
        else:
            pool_changed(key)

    @staticmethod
    def _validate_key(key: str, label: str = "pool key") -> str:
        from prompt_programs.store import valid_key
        if not valid_key(key):
            raise ValueError(f"not a {label}: {key!r}")
        return key

    def _get_pool_unlocked(self, key: str, *, create: bool = False) -> Optional[_PoolState]:
        pool = self._state.pools.get(key)
        if pool is not None:
            self._state.pools.move_to_end(key)
            return pool
        if not create:
            return None
        pool = _PoolState()
        self._state.pools[key] = pool
        self._state.pools.move_to_end(key)
        while len(self._state.pools) > self._state.max_pools:
            _, gone = self._state.pools.popitem(last=False)
            if isinstance(gone.session, dict) and gone.session.get("thread"):
                llm_threads.end_data(gone.session["thread"])   # the pool is gone: so is its plan thread
        return pool

    def batches(self, key: str) -> List[Dict[str, Any]]:
        try:
            self._validate_key(key)
        except ValueError:
            return []
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None:
                return []
            return [copy.deepcopy(rec) for rec in pool.batches if isinstance(rec, dict)]

    def variants(self, key: str) -> List[Dict[str, Any]]:
        """The pool in order: {"text", "seeds", "batch", ...} (with optional typicality metadata
        and local judge "judge"/"quarantined" fields); the first of two texts that differ only in
        case and spacing wins. A text the user removed is never in it."""
        seen: set = set(self.removed(key))
        records = self.batches(key)
        # Seeds the writer rejected after the variant landed (a turn's tally: its "unseeded").
        unseeded: Dict[str, set] = {}
        for rec in records:
            for t, labels in (rec.get("unseeded") or {}).items():
                unseeded.setdefault(t, set()).update(labels or ())
        meta = self._read_judge_meta(key)
        jscores = meta.get("scores") or {}
        qmap = meta.get("quarantined") or {}
        out: List[Dict[str, Any]] = []
        for rec in records:
            turn = rec.get("turn")
            for v in rec.get("variants") or []:
                if not isinstance(v, dict) or not isinstance(v.get("text"), str) or not v["text"].strip():
                    continue
                n = _norm(v["text"])
                if n in seen:
                    continue
                seen.add(n)
                seeds = {k: x for k, x in (v.get("seeds") or {}).items() if k not in unseeded.get(n.lower(), ())}
                item: Dict[str, Any] = {"text": v["text"], "seeds": seeds, "batch": rec.get("batch")}
                if isinstance(turn, int) and not isinstance(turn, bool):
                    item["turn"] = turn
                if v.get("typical"):
                    item["typical"] = True
                if isinstance(v.get("score"), (int, float)) and not isinstance(v.get("score"), bool):
                    item["score"] = float(v["score"])
                sc = jscores.get(n)
                if isinstance(sc, dict) and "broken" in sc:
                    item["judge"] = {"broken": float(sc["broken"]), "weirdness": float(sc.get("weirdness", 0.0))}
                if n in qmap:
                    item["quarantined"] = True
                out.append(item)
        return out

    def has(self, key: str) -> bool:
        return bool(self.variants(key))

    def append(self, key: str, record: Dict[str, Any]) -> None:
        self._validate_key(key)
        with self._lock:
            pool = self._get_pool_unlocked(key, create=True)
            assert pool is not None
            pool.batches.append(copy.deepcopy(record))
        self._notify_pool_changed(key)

    def session(self, key: str) -> Dict[str, Any]:
        """The pool's session log as stored (variants.Session.to_dict), {} when there is none."""
        try:
            self._validate_key(key)
        except ValueError:
            return {}
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None or not isinstance(pool.session, dict):
                return {}
            return copy.deepcopy(pool.session)

    def save_session(self, key: str, session: Dict[str, Any]) -> None:
        """Replace the pool's session log."""
        self._validate_key(key)
        with self._lock:
            pool = self._get_pool_unlocked(key, create=True)
            assert pool is not None
            pool.session = copy.deepcopy(session) if isinstance(session, dict) else {}

    def removed(self, key: str) -> List[str]:
        """The texts removed from a pool (normalized)."""
        try:
            self._validate_key(key)
        except ValueError:
            return []
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None:
                return []
            return list(pool.removed)

    def remove(self, key: str, texts: Sequence[str]) -> None:
        """Remove variants from a pool for good: never drawn or listed again, even when a later
        batch writes the same text."""
        self._validate_key(key)
        with self._lock:
            pool = self._get_pool_unlocked(key, create=True)
            assert pool is not None
            pool.removed = list(dict.fromkeys([*pool.removed, *(_norm(t) for t in texts if str(t).strip())]))

    def unremove(self, key: str, texts: Sequence[str]) -> None:
        """Restore previously removed variants to a pool (inverse of remove)."""
        self._validate_key(key)
        drop = {_norm(t) for t in texts if str(t).strip()}
        if not drop:
            return
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None:
                return
            pool.removed = [t for t in pool.removed if t not in drop]

    def uses(self, key: str) -> Dict[str, int]:
        try:
            self._validate_key(key)
        except ValueError:
            return {}
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None:
                return {}
            return dict(pool.uses)

    def seeded(self, entry_key: str, seed: int) -> Dict[str, str]:
        """What a draw with an explicit draw seed drew for a prompt before ({slot: text}), so the
        same seed and choices repeat it though use counts have moved since; {} when none."""
        try:
            self._validate_key(entry_key, "prompt key")
        except ValueError:
            return {}
        with self._lock:
            bucket = self._state.seeds.get(entry_key)
            if bucket is None:
                return {}
            self._state.seeds.move_to_end(entry_key)
            got = bucket.get(str(seed))
            return {str(k): str(v) for k, v in got.items()} if isinstance(got, dict) else {}

    def remember(self, entry_key: str, seed: int, texts: Dict[str, str]) -> None:
        """Keep a draw made with an explicit draw seed (the latest SEEDS_KEPT per prompt)."""
        self._validate_key(entry_key, "prompt key")
        with self._lock:
            bucket = self._state.seeds.get(entry_key)
            if bucket is None:
                bucket = {}
                self._state.seeds[entry_key] = bucket
            self._state.seeds.move_to_end(entry_key)
            bucket.pop(str(seed), None)
            bucket[str(seed)] = {str(k): str(v) for k, v in texts.items()}
            if len(bucket) > SEEDS_KEPT:
                trimmed = dict(list(bucket.items())[-SEEDS_KEPT:])
                self._state.seeds[entry_key] = trimmed
            while len(self._state.seeds) > self._state.max_seeds:
                self._state.seeds.popitem(last=False)

    def mark_used(self, key: str, texts: Sequence[str]) -> Dict[str, int]:
        """Count one draw of each text; returns the counts after."""
        self._validate_key(key)
        with self._lock:
            pool = self._get_pool_unlocked(key, create=True)
            assert pool is not None
            for t in texts:
                n = _norm(t)
                pool.uses[n] = pool.uses.get(n, 0) + 1
            return dict(pool.uses)

    def unmark_used(self, key: str, texts: Sequence[str]) -> None:
        """Take back one counted draw of each text (a buffered draw dropped before it shipped)."""
        self._validate_key(key)
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None:
                return
            for t in texts:
                n = _norm(t)
                if pool.uses.get(n, 0) > 1:
                    pool.uses[n] -= 1
                else:
                    pool.uses.pop(n, None)

    # -- local judge metadata (scores, soft-quarantine, broken rejection counts)
    def _read_judge_meta(self, key: str) -> Dict[str, Any]:
        try:
            self._validate_key(key)
        except ValueError:
            return _empty_judge_meta()
        with self._lock:
            pool = self._get_pool_unlocked(key)
            if pool is None:
                return _empty_judge_meta()
            got = pool.judge
            return {
                "scores": {k: dict(v) for k, v in (got.get("scores") or {}).items() if isinstance(v, dict)},
                "quarantined": {k: dict(v) for k, v in (got.get("quarantined") or {}).items() if isinstance(v, dict)},
                "rejections": dict(got.get("rejections") or {}),
            }

    def _write_judge_meta_unlocked(self, key: str, meta: Dict[str, Any]) -> None:
        self._validate_key(key)
        pool = self._get_pool_unlocked(key, create=True)
        assert pool is not None
        pool.judge = copy.deepcopy(meta)

    def _pool_norms(self, key: str) -> List[str]:
        seen: set = set(self.removed(key))
        out: List[str] = []
        for rec in self.batches(key):
            for v in rec.get("variants") or []:
                if not isinstance(v, dict) or not isinstance(v.get("text"), str) or not v["text"].strip():
                    continue
                n = _norm(v["text"])
                if n not in seen:
                    seen.add(n)
                    out.append(n)
        return out

    def judge_meta(self, key: str) -> Dict[str, Any]:
        """Local judge metadata for a pool: scores, soft-quarantined entries, rejection counts."""
        return self._read_judge_meta(key)

    def judge_scores(self, key: str) -> Dict[str, Dict[str, Any]]:
        """Per-variant (normalized) local judge scores: {norm: {"broken", "weirdness", "judge"}}."""
        return self.judge_meta(key)["scores"]

    def quarantined(self, key: str) -> Dict[str, Dict[str, Any]]:
        """Per-variant (normalized) soft-quarantine records."""
        return self.judge_meta(key)["quarantined"]

    def rejections(self, key: str) -> Dict[str, int]:
        """Per-variant (normalized) draw-time broken rejection counts."""
        return self.judge_meta(key)["rejections"]

    def save_judge_scores(
        self,
        key: str,
        scores: Dict[str, Tuple[float, float]],
        *,
        judge_version: str = "",
        quarantine_cut: float = PRESCORE_QUARANTINE_CUT,
        min_pool: int = QUARANTINE_MIN_POOL,
    ) -> List[str]:
        """Persist local ONNX pre-scores for a pool and soft-quarantine variants with
        broken > quarantine_cut (worst first) while keeping at least `min_pool` active
        variants drawable. Returns newly quarantined normalized texts."""
        if not scores:
            return []
        newly: List[str] = []
        with self._lock:
            cur = self._read_judge_meta(key)
            jscores = {k: dict(v) for k, v in (cur.get("scores") or {}).items() if isinstance(v, dict)}
            qmap = {k: dict(v) for k, v in (cur.get("quarantined") or {}).items() if isinstance(v, dict)}
            rejs = dict(cur.get("rejections") or {})
            pool_norms = self._pool_norms(key)
            pool_set = set(pool_norms)
            jver = str(judge_version or "")
            candidates: List[Tuple[float, str]] = []
            for text, pair in scores.items():
                n = _norm(text)
                if not n:
                    continue
                broken = float(pair[0])
                weird = float(pair[1])
                jscores[n] = {"broken": round(broken, 4), "weirdness": round(weird, 4), "judge": jver}
                if n in qmap and qmap[n].get("reason") == "prescore" and broken <= quarantine_cut:
                    qmap.pop(n, None)
                if n in pool_set and broken > quarantine_cut and n not in qmap:
                    candidates.append((broken, n))
            if candidates and pool_norms:
                candidates.sort(reverse=True)
                active = sum(1 for pn in pool_norms if pn not in qmap)
                floor = min(len(pool_norms), max(0, int(min_pool)))
                for broken, n in candidates:
                    if active <= floor:
                        break
                    qmap[n] = {"reason": "prescore", "broken": round(broken, 4), "judge": jver, "at": time.time()}
                    active -= 1
                    newly.append(n)
            self._write_judge_meta_unlocked(key, {"scores": jscores, "quarantined": qmap, "rejections": rejs})
        if newly:
            self._notify_pool_changed(key)
        return newly

    def record_rejections(
        self,
        key: str,
        texts: Sequence[str],
        *,
        threshold: int = AUTO_QUARANTINE_REJECTIONS,
        min_pool: int = QUARANTINE_MIN_POOL,
    ) -> List[str]:
        """Increment broken rejection counts for known pool variants and auto-quarantine any
        variant reaching `threshold` rejections while keeping at least `min_pool` active
        variants drawable. Returns newly quarantined normalized texts."""
        if not texts:
            return []
        newly: List[str] = []
        with self._lock:
            pool_norms = self._pool_norms(key)
            if not pool_norms:
                return []
            pool_set = set(pool_norms)
            matched = list(dict.fromkeys(_norm(t) for t in texts if _norm(t) in pool_set))
            if not matched:
                return []
            cur = self._read_judge_meta(key)
            jscores = {k: dict(v) for k, v in (cur.get("scores") or {}).items() if isinstance(v, dict)}
            qmap = {k: dict(v) for k, v in (cur.get("quarantined") or {}).items() if isinstance(v, dict)}
            rejs = dict(cur.get("rejections") or {})
            for n in matched:
                rejs[n] = rejs.get(n, 0) + 1
            cut = max(1, int(threshold))
            active = sum(1 for pn in pool_norms if pn not in qmap)
            floor = min(len(pool_norms), max(0, int(min_pool)))
            ordered = sorted(
                matched,
                key=lambda n: (rejs.get(n, 0), float((jscores.get(n) or {}).get("broken", 0.0))),
                reverse=True,
            )
            for n in ordered:
                if n in qmap or rejs.get(n, 0) < cut:
                    continue
                if active <= floor:
                    break
                qmap[n] = {"reason": "auto", "rejections": rejs[n], "at": time.time()}
                active -= 1
                newly.append(n)
            self._write_judge_meta_unlocked(key, {"scores": jscores, "quarantined": qmap, "rejections": rejs})
        if newly:
            self._notify_pool_changed(key)
        return newly

    def unquarantine(self, key: str, texts: Optional[Sequence[str]] = None) -> List[str]:
        """Restore soft-quarantined variants (specified `texts`, or all when None) and clear
        their rejection counts. Returns restored normalized texts."""
        restored: List[str] = []
        with self._lock:
            cur = self._read_judge_meta(key)
            jscores = {k: dict(v) for k, v in (cur.get("scores") or {}).items() if isinstance(v, dict)}
            qmap = {k: dict(v) for k, v in (cur.get("quarantined") or {}).items() if isinstance(v, dict)}
            rejs = dict(cur.get("rejections") or {})
            targets = list(qmap) if texts is None else list(dict.fromkeys(_norm(t) for t in texts if str(t).strip()))
            changed = False
            for n in targets:
                if n in qmap:
                    qmap.pop(n, None)
                    restored.append(n)
                    changed = True
                if n in rejs:
                    rejs.pop(n, None)
                    changed = True
            if changed:
                self._write_judge_meta_unlocked(key, {"scores": jscores, "quarantined": qmap, "rejections": rejs})
        if restored:
            self._notify_pool_changed(key)
        return restored


# --------------------------------------------------------------------------- the user's choice

@dataclass(frozen=True)
class Choice:
    """What the user chose for one slot in the chooser (choices.py hands it over)."""
    values: Tuple[str, ...] = ()       # pinned variants (a text not in the pool still holds)
    add: Tuple[str, ...] = ()          # the user's own variants: drawn with the pool
    as_written: bool = False
    off: bool = False
    pins: Pins = field(default_factory=Pins)

    @classmethod
    def of(cls, obj: Any, add: Sequence[str] = ()) -> "Choice":
        """A slot's choice from the editor's wire form (stimma-plans VARIANTS_IMPL.md section 4)."""
        def strings(v: Any) -> Tuple[str, ...]:
            items = v if isinstance(v, (list, tuple)) else [v] if v is not None else []
            return tuple(dict.fromkeys(str(x) for x in items if x is not None and str(x).strip()))
        def years(v: Any) -> Tuple[int, ...]:
            items = v if isinstance(v, (list, tuple)) else [v] if v is not None else []
            return tuple(dict.fromkeys(int(x) for x in items if not isinstance(x, bool) and
                                       (isinstance(x, int) or (isinstance(x, str) and x.strip().isdigit()))))
        o = obj if isinstance(obj, dict) else {}
        seeds = o.get("seeds") if isinstance(o.get("seeds"), dict) else {}
        d = seeds.get("descent") if isinstance(seeds.get("descent"), dict) else {}
        g = seeds.get("gender") if isinstance(seeds.get("gender"), dict) else {}
        a = seeds.get("age") if isinstance(seeds.get("age"), dict) else {}
        groups = d.get("groups") if isinstance(d.get("groups"), dict) else {}
        pins = Pins(descent=strings(d.get("values")), regions=strings(groups.get("region")),
                    gender=strings(g.get("values")), age=strings(a.get("values")), years=years(a.get("years")))
        return cls(values=strings(o.get("values")), add=tuple(dict.fromkeys([*strings(o.get("add")), *strings(add)])),
                   as_written=o.get("as_written") is True, off=o.get("off") is True, pins=pins)

    def to_dict(self) -> Optional[Dict[str, Any]]:
        """The choice as /pools echoes it, or None for no choice."""
        if self.off:
            return {"off": True}
        if self.as_written:
            return {"as_written": True}
        out: Dict[str, Any] = {}
        if self.values:
            out["values"] = list(self.values)
        seeds: Dict[str, Any] = {}
        if self.pins.descent or self.pins.regions:
            seeds["descent"] = {"values": list(self.pins.descent), "groups": {"region": list(self.pins.regions)}}
        if self.pins.gender:
            seeds["gender"] = {"values": list(self.pins.gender)}
        if self.pins.age or self.pins.years:
            seeds["age"] = {"values": list(self.pins.age), **({"years": list(self.pins.years)} if self.pins.years else {})}
        if seeds:
            out["seeds"] = seeds
        return out or None


def matches(seeds: Dict[str, Any], pins: Pins) -> bool:
    """Whether a variant written with `seeds` is what the picked seeds ask for."""
    picked = pins.descents()
    if picked is not None and str(seeds.get("descent") or "") not in set(picked):
        return False
    if pins.gender and str(seeds.get("gender") or "") not in set(pins.gender):
        return False
    if pins.age or pins.years:
        from prompt_programs.age_bands import bands_of
        age = seeds.get("age")
        if not (set((*stages_of(age), *bands_of(age))) & set(pins.age) or (pins.years and age in year_ages(pins.years))):
            return False   # its recorded age is in none of the picked stages or years (or it has none)
    return True


@dataclass
class Pick:
    """One slot's draw: its text (None: left out) and where it came from."""
    text: Optional[str]
    source: str                         # variant, own, pinned, fixed, words, off
    seeds: Dict[str, Any] = field(default_factory=dict)

    @property
    def counted(self) -> bool:
        """A draw that counts toward the pool's use counts: anything that shipped from the pool or
        the user's own, held ones included (the judge holds the slots it doesn't reroll)."""
        return self.source in ("variant", "own", "pinned", "fixed") and self.text is not None


def _least(rng: random.Random, items: Sequence[Dict[str, Any]], uses: Dict[str, int]) -> Dict[str, Any]:
    low = min(uses.get(_norm(v["text"]), 0) for v in items)
    return rng.choice([v for v in items if uses.get(_norm(v["text"]), 0) == low])


def _typicality(v: Dict[str, Any], idx: int, total: int) -> float:
    """Typicality signal in [0.0, 1.0] (1.0 = most typical/earliest, 0.0 = spiciest/latest),
    blending seed typicality (typical flag / tier score), turn index, and pool order."""
    if v.get("own"):
        return 0.85
    pos = 1.0 - idx / max(1, total - 1) if total > 1 else 1.0
    turn_val = v.get("turn")
    turn_score = (1.0 / (1.0 + 0.5 * max(0, turn_val))) if isinstance(turn_val, int) and not isinstance(turn_val, bool) else None
    if v.get("typical"):
        seed_score: Optional[float] = 1.0
    elif isinstance(v.get("score"), (int, float)) and not isinstance(v.get("score"), bool):
        seed_score = max(0.0, min(1.0, float(v["score"])))
    else:
        seed_score = None
    if seed_score is not None:
        if turn_score is not None:
            return 0.60 * seed_score + 0.25 * turn_score + 0.15 * pos
        return 0.75 * seed_score + 0.25 * pos
    if turn_score is not None:
        return 0.55 * turn_score + 0.45 * pos
    return 0.35 + 0.50 * pos


def _judge_log_weight(it: Dict[str, Any], variety: float) -> float:
    """Log-weight adjustment from local ONNX judge weirdness metadata (0.0 when unscored or at variety=1.0)."""
    j = it.get("judge")
    if not isinstance(j, dict) or "weirdness" not in j:
        return 0.0
    from prompt_programs.fix import weirdness_weight
    w = weirdness_weight(float(j["weirdness"]), variety)
    return math.log(max(1e-6, w))


def _draw(rng: random.Random, items: Sequence[Dict[str, Any]], uses: Dict[str, int],
          variety: float = DEFAULT_VARIETY) -> Dict[str, Any]:
    """Variety-controlled draw reacting immediately to continuous variety in [0.0, 1.0]:
    - At 0.0: concentrates strongly on the most typical / earliest variants (soft use penalty so
      repeated draws stay grounded near mode collapse).
    - At default (~0.55): restricts to the strict least-used band while weighting grounded variants
      strongly ahead of spicier ones so every round opens grounded and rotates without repeats.
    - At 1.0: strict least-used band with flat-to-tail-boosted weights so unusual/wild variants
      get full airtime.
    When variants carry local ONNX judge weirdness scores, high-weirdness variants are smoothly
    down-weighted via weirdness_weight() at lower variety values."""
    if len(items) <= 1:
        return items[0]
    v = clamp_variety(variety)
    total = len(items)
    counts = [uses.get(_norm(it["text"]), 0) for it in items]
    low = min(counts)
    if v <= DEFAULT_VARIETY:
        beta = 8.0 + (2.4 - 8.0) * (v / DEFAULT_VARIETY)
    else:
        beta = 2.4 + (-1.5 - 2.4) * ((v - DEFAULT_VARIETY) / (1.0 - DEFAULT_VARIETY))
    if v >= 0.35:
        cands = [(idx, it) for idx, it in enumerate(items) if counts[idx] == low]
        log_ws = [beta * _typicality(it, idx, total) + _judge_log_weight(it, v) for idx, it in cands]
    else:
        rot = 0.6 + (v / 0.35) * 6.0
        cands = list(enumerate(items))
        log_ws = [beta * _typicality(it, idx, total) - rot * (counts[idx] - low) + _judge_log_weight(it, v)
                  for idx, it in cands]
    max_lw = max(log_ws)
    weights = [math.exp(lw - max_lw) for lw in log_ws]
    tot = sum(weights)
    if tot <= 0:
        return rng.choice([it for _, it in cands])
    x = rng.random() * tot
    for (_, it), w in zip(cands, weights):
        x -= w
        if x <= 0:
            return it
    return cands[-1][1]


def _active_pool(cands: Sequence[Dict[str, Any]], min_pool: int = QUARANTINE_MIN_POOL) -> List[Dict[str, Any]]:
    """Filter soft-quarantined variants out of a candidate list (never filtering the user's own).
    If no active variants remain (e.g. a narrow seed pin or every active option was removed),
    rescue the least-broken quarantined variants up to `min_pool` so drawing never goes empty."""
    if not any(v.get("quarantined") and not v.get("own") for v in cands):
        return list(cands)
    active = [v for v in cands if not v.get("quarantined") or v.get("own")]
    if active:
        return active
    floor = min(len(cands), max(1, int(min_pool)))
    quar = [(i, v) for i, v in enumerate(cands) if v.get("quarantined") and not v.get("own")]
    quar.sort(key=lambda iv: (float((iv[1].get("judge") or {}).get("broken", 1.0)), iv[0]))
    rescued = {i for i, _ in quar[:floor]}
    return [v for i, v in enumerate(cands) if i in rescued]


def drawable(variants: Sequence[Dict[str, Any]], choice: Choice) -> List[Dict[str, Any]]:
    """What a slot draws from now: the pinned variants, else the pool's variants whose seeds match
    the picked seeds (with the user's own), else the pool and the user's own. Soft-quarantined
    variants are excluded while preserving pinned/own variants and a non-empty fallback."""
    by = {_norm(v["text"]): v for v in variants}
    own = [{"text": t, "seeds": {}, "own": True} for t in choice.add if _norm(t) not in by]
    if choice.values:
        return [{**by[_norm(t)], "pinned": True} if _norm(t) in by else {"text": t, "seeds": {}, "pinned": True}
                for t in choice.values]
    pool = list(variants) if choice.pins.gender else unasked(variants)   # a gender is asked only by its pick
    if choice.pins:
        hit = [v for v in pool if matches(v.get("seeds") or {}, choice.pins)]
        return _active_pool(hit + own) if hit else []
    return _active_pool(pool + own)


def unasked(variants: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What a slot draws from with nothing picked: a variant written for an opt-in gender (a
    trans woman pinned for <chef> and unpinned since) only where no variant was written for a
    gender drawn unasked (the words asked for it: "a trans woman")."""
    from prompt_programs.variants import opt_in_who
    opt = opt_in_who()
    said = [str((v.get("seeds") or {}).get("gender") or "") for v in variants]
    if not any(g and g not in opt for g in said):
        return list(variants)
    return [v for v, g in zip(variants, said) if g not in opt]


def pick(variants: Sequence[Dict[str, Any]], uses: Dict[str, int], choice: Choice, rng: random.Random, words: str,
         fixed: Optional[str] = None, *, variety: float = DEFAULT_VARIETY) -> Pick:
    """One slot's value for one image. Never raises and never comes back with nothing to draw:
    a slot whose pool is empty (not written yet, failed, or nothing matching the picked seeds)
    goes in as its own words, with a single picked descent before them."""
    if choice.off:
        return Pick(None, "off")
    if choice.as_written:
        return Pick(words, "words")
    if isinstance(fixed, str) and fixed.strip():
        return Pick(fixed, "fixed")
    items = drawable(variants, choice)
    if not items:
        picked = choice.pins.descents() if not choice.values else None
        if picked and len(picked) == 1 and not choice.pins.regions:
            return Pick(f"{picked[0]} {words}", "words", {"descent": picked[0]})
        return Pick(words, "words")
    v = _least(rng, items, uses) if choice.values else _draw(rng, items, uses, variety)
    source = "pinned" if v.get("pinned") else "own" if v.get("own") else "variant"
    return Pick(v["text"], source, dict(v.get("seeds") or {}))


def due(variants: Sequence[Dict[str, Any]], uses: Dict[str, int], choice: Choice) -> bool:
    """Whether a slot's pool wants a top-up: TOPUP_AT of what it draws from has been drawn this
    round (more than the least-drawn has), or the picked seeds match nothing yet. Pinned variants
    never ask for more."""
    if choice.off or choice.as_written or choice.values or len(variants) >= MAX_POOL:
        return False
    items = drawable(variants, choice)
    if choice.pins and len(items) < MIN_MATCH:
        return True   # a narrow pick (Korean, trans woman) would repeat its few matches
    if not items:
        return False
    counts = [uses.get(_norm(v["text"]), 0) for v in items]
    low = min(counts)
    return sum(1 for c in counts if c > low) / len(counts) >= TOPUP_AT


def in_pool(variants: Sequence[Dict[str, Any]], seed: str) -> Dict[str, int]:
    """How many of a pool's variants carry each value of one seed (descent, gender); for age, by
    numeric age band (a 35-year-old counts only for 35-39)."""
    from prompt_programs.age_bands import bands_of
    out: Dict[str, int] = {}
    for v in variants:
        s = (v.get("seeds") or {}).get(seed)
        if isinstance(s, str) and s:
            for k in (bands_of(s) if seed == "age" else (s,)):
                out[k] = out.get(k, 0) + 1
    return out


def in_pool_years(variants: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """How many of a pool's variants carry each recorded age, by year ("24": 3; JSON keys are text)."""
    out: Dict[str, int] = {}
    for v in variants:
        s = (v.get("seeds") or {}).get("age")
        if isinstance(s, str) and stages_of(s):
            k = str(age_years(s))
            out[k] = out.get(k, 0) + 1
    return out


def _gender_fits(g: Any, fits: Optional[Sequence[str]]) -> List[str]:
    """The genders a person's picker offers: what their words allow, and the opt-in ones (drawn
    only when asked, but always pickable) that agree with it: all of them where the words leave
    gender open ("chef"), those of its presentation where they don't ("woman": trans woman)."""
    every = [v.text for v in g.values]
    if not fits:
        return every
    allowed = set(fits)
    common = [v for v in g.values if not v.opt_in]
    if {v.text for v in common} <= allowed:
        return every
    shown = {p for v in g.values if v.text in allowed for p in (v.tags.get("presentation") or ())}
    return [v.text for v in g.values if v.text in allowed
            or (v.opt_in and set(v.tags.get("presentation") or ()) & shown)]


def person_pickers(variants: Sequence[Dict[str, Any]], choice: Choice, *, fits: Optional[Sequence[str]] = None,
                   gender_fits: Optional[Sequence[str]] = None,
                   ages: Optional[Dict[str, List[str]]] = None, gender_list: Optional[str] = "",
                   descent: Optional[str] = "", age: bool = True) -> Dict[str, Any]:
    """A person slot's descent, gender and age pickers for /pools (VARIANTS_IMPL.md section 4):
    descent browsed by its list's browse facet (Region > heritage), what the words allow of it
    (`fits`), what is picked and how many variants carry each value; the same for gender, a short
    list shown whole (`gender_fits`: what the words allow of it); age by numeric bands, only the
    bands the person may be (`ages`: seeding.age_choices, their narrowed ages and the minors
    rules; None: every adult band), each with the span of years it holds for them. Several people
    seed differently (seeding.plan): a couple's gender row is who they are (`gender_list`, the
    couple list), a family or group has none (None), a group or a figure with no heritage no
    descent row (`descent`: the heritage list, an elf's clans; None for none), and a family or
    group no age row. "" (the defaults): the first heritage and who lists the kinds declare."""
    from prompt_programs.vocab import vocabulary
    vocab = vocabulary()
    if descent == "":
        descent = (vocab.heritage_lists()[:1] or [None])[0]
    if gender_list == "":
        gender_list = next((r.list for k in vocab.ordered_kinds() for r in k.draws
                            if r.role == "who" and isinstance(r.list, str)), None)
    out: Dict[str, Any] = {}
    d = vocab.get(descent) if descent else None
    if d is not None:
        facet = d.browse
        parts: Dict[str, List[str]] = {p: [] for p in d.local_facets.get(facet, ())} if facet else {}
        for v in d.values:
            for p in (v.tags.get(facet) or ()) if facet else ():
                parts.setdefault(str(p), []).append(v.text)
        out["descent"] = {"list": d.id, "label": d.label, "browse": facet,
                          "parts": [{"id": p, "values": vs} for p, vs in parts.items() if vs],
                          "fits": list(fits) if fits else [v.text for v in d.values],
                          "picked": {"values": list(choice.pins.descent), "groups": {facet or "region": list(choice.pins.regions)}},
                          "in_pool": in_pool(variants, "descent")}
    g = vocab.get(gender_list) if gender_list else None
    if g is not None:
        out["gender"] = {"list": g.id, "label": g.label, "options": [v.text for v in g.values],
                         "fits": _gender_fits(g, gender_fits),
                         "picked": {"values": list(choice.pins.gender)}, "in_pool": in_pool(variants, "gender")}
    a = vocab.get(AGE) if age else None
    if a is not None:
        from prompt_programs.age_bands import bands
        stages = ages if ages is not None else bands()
        allowed = {t for ts in stages.values() for t in ts}
        legacy = age_stages(sorted(allowed))
        out["age"] = {"list": a.id, "label": a.label, "browse": "age_band", "options": list(stages),
                      "legacy_stages": {st: [age_years(t) for t in ts] for st, ts in legacy.items()},
                      "stages": [{"id": st, "label": st.replace("-", "–"),
                                  "span": [min(age_years(t) for t in ts), max(age_years(t) for t in ts)],
                                  "years": [age_years(t) for t in ts]}
                                 for st, ts in stages.items()],
                      "fits": list(stages), "picked": {"values": list(choice.pins.age), "years": list(choice.pins.years)},
                      "in_pool": in_pool(variants, "age"), "in_pool_years": in_pool_years(variants)}
    return out


# --------------------------------------------------------------------------- the cap on streams in flight

class CallGate:
    """At most `limit` holders at once, granted in priority order (lowest first; ties in arrival
    order). Requests arriving within `settle` seconds of each other are weighed together. An
    urgent one (a pick, More like these) may run `extra` beyond the limit. The profile's cap on
    writer streams, and (limit 1) a pool's one turn at a time."""

    def __init__(self, limit: int = STREAMS, extra: int = URGENT_STREAMS, settle: float = GATE_SETTLE):
        self.limit, self.extra, self.settle = limit, extra, settle
        self._pending: Optional[asyncio.TimerHandle] = None
        self.running = 0
        self._waiting: List[Tuple[Tuple[int, ...], int, bool, "asyncio.Future[None]"]] = []
        self._seq = itertools.count()

    @property
    def idle(self) -> bool:
        return self.running == 0 and not any(not f.done() for *_, f in self._waiting)

    @contextlib.asynccontextmanager
    async def slot(self, priority: Tuple[int, ...], urgent: bool = False):
        fut: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (priority, next(self._seq), urgent, fut))
        if self._pending is None:
            self._pending = asyncio.get_running_loop().call_later(self.settle, self._settled)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self._release()   # granted as it was cancelled
            raise
        try:
            yield
        finally:
            self._release()

    def _settled(self) -> None:
        self._pending = None
        self._pump()

    def _release(self) -> None:
        """A holder is done: the next grant waits `settle`, so the holder's own next request (a
        write's next turn) is weighed with the ones already waiting."""
        self.running -= 1
        if self.settle <= 0:
            self._pump()
        elif self._pending is None:
            self._pending = asyncio.get_running_loop().call_later(self.settle, self._settled)

    def _pump(self) -> None:
        while self._waiting:
            _, _, urgent, fut = self._waiting[0]
            if fut.done():   # cancelled while waiting
                heapq.heappop(self._waiting)
                continue
            if self.running >= self.limit + (self.extra if urgent else 0):
                return
            heapq.heappop(self._waiting)
            self.running += 1
            fut.set_result(None)


# --------------------------------------------------------------------------- writing in the background

@dataclass
class Job:
    """One write for one pool: one or more turns of its session."""
    key: str
    slot: Slot
    seeds: Seeds
    role: str = "first"                # early (an unseeded opening turn while its seeds are narrowed), first, top_up, more
    pins: Pins = field(default_factory=Pins)
    project_id: Optional[int] = None
    model: str = ""
    variety: float = DEFAULT_VARIETY
    label: str = ""
    template: str = ""
    scope_key: Optional[str] = None
    profile_id: Optional[str] = None
    session_id: Optional[str] = None
    asked: bool = False                # queued by an explicit ask (submit(retry=True)), not by itself

    @property
    def high(self) -> bool:
        """Written ahead of a prepare that's reading: a first pool, More like these, or a top-up
        for seeds the user just picked."""
        return self.role != "top_up" or bool(self.pins)

    @property
    def urgent(self) -> bool:
        """Someone is waiting to see it: More like these, or a batch for seeds the user picked. Its
        turns go next in the pool's session, ahead of any background turn, and may run beyond the
        profile's cap on streams."""
        return self.role == "more" or (self.role == "top_up" and bool(self.pins))

    @property
    def rank(self) -> int:
        """Priority: what someone waits for, then first writes (every slot's first turn before
        any slot's later ones), then background top-ups."""
        return 0 if self.urgent else 1 if self.role in ("first", "early") else 2

    @property
    def lane(self) -> str:
        """What one write at a time is held to: the pool, or for an early turn, a pick or More like
        these a lane of their own, so they never wait for (or are refused by) a background write of
        the same pool. Their turns still go one at a time in the pool's one session."""
        if self.role == "early":
            return f"{self.key}|early"
        if self.role == "more":
            return f"{self.key}|more"
        return f"{self.key}|pick" if self.role == "top_up" and self.pins else self.key


LANES = ("", "|pick", "|early", "|more")


class PoolWriter:
    """A profile's pool writes, run on the event loop. Each pool has one session (its chat log,
    stored with it); a write is one or more turns of it, one turn at a time per pool, the most
    urgent waiting turn next. At most STREAMS turns stream at once per profile. `submit()` is safe
    from any thread (a draw may run in a worker thread). A background top-up gives way while
    `paused()` (a prepare is reading on the same chat model). A write that keeps nothing is never
    stored: `failed(key)` says why until the next first write is asked."""

    def __init__(self, store: VariantStore, ask: Ask = ask_writer, paused: Optional[Callable[[], bool]] = None,
                 streams: int = STREAMS, config: Optional[Callable[[Optional[int]], Any]] = None):
        self.store, self.ask = store, ask
        self._resolve = config   # the writer's model config for a project (tests); None: the app's
        self.paused = paused or (lambda: False)
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()
        self._inflight: Dict[str, "asyncio.Future[List[str]]"] = {}
        self._queued: List[Job] = []
        self._failed: Dict[str, Tuple[str, float]] = {}   # key -> (why, when)
        # Pools whose turn came back empty or refused after their one restart: they stand as written,
        # and nothing but More like these asks the writer for them again (key -> why).
        self._as_written: Dict[str, str] = {}
        self._early: set = set()   # pools an unseeded opening turn was asked for (once each)
        self._thin: set = set()    # pools whose short first write was asked again (once each)
        self._prescore: set = set()   # background local-ONNX pre-score tasks
        self._gate: Optional[CallGate] = None
        self._turns: Dict[str, CallGate] = {}   # per pool: one turn at a time, by priority
        self._cuts: Dict[str, asyncio.Event] = {}   # per pool: set to cut its background top-up's turn now
        self._streams = streams
        self._active_runs = 0
        self.calls = 0   # turns asked

    async def _config(self, job: "Job") -> Any:
        """The writer's model config, to tell whether a pool's plan thread goes on; None when unknown
        (a message list then, as before)."""
        try:
            if self._resolve is not None:
                return await self._resolve(job.project_id)
            from llm_resolver import get_effective_llm_config
            return await get_effective_llm_config("tool_assistant", job.project_id)
        except Exception:   # no model configured: the call itself says so
            return None

    # -- state
    def is_active(self) -> bool:
        with self._lock:
            return bool(
                self._inflight
                or self._queued
                or self._turns
                or self._prescore
                or self._active_runs > 0
            )

    def busy(self, key: str) -> bool:
        with self._lock:
            return any(f"{key}{x}" in self._inflight for x in LANES) or any(j.key == key for j in self._queued)

    def first_written(self, key: str) -> bool:
        """Whether a pool's first write is stored: an unseeded opening turn alone isn't it, and nor
        is one that kept fewer than MIN_POOL (most of its turns failed or were unreadable) until it
        has been asked again once; a top-up or More like these stored means it was."""
        batches = [b for b in self.store.batches(key) if b.get("role") != "early" and b.get("variants")]
        if not batches:
            return False
        return key in self._thin or any(b.get("role") != "first" for b in batches) or \
            sum(len(b["variants"]) for b in batches) >= MIN_POOL

    def failed(self, key: str) -> Optional[str]:
        got = self._failed.get(key)
        return got[0] if got else self._as_written.get(key)

    def state(self, key: str, stand_in: Optional[str] = None) -> str:
        """ready (a pool, or a stand-in, to draw from), writing, or as_written (the writer gave
        nothing; it stands as its words until asked again)."""
        if self.store.has(key) or (stand_in and self.store.has(stand_in)):
            return "ready"
        if self.busy(key):
            return "writing"
        return "as_written" if key in self._failed or key in self._as_written else "writing"

    # -- queueing
    def attach(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """Start writing on `loop` (the running one by default); jobs queued before start then."""
        loop = loop or asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop = loop
            self._gate = None
            self._turns = {}
        with self._lock:
            queued, self._queued = self._queued, []
        for job in queued:
            with self._lock:
                self._inflight[job.lane] = None
            loop.call_soon_threadsafe(self._start, job)

    def submit(self, job: Job, retry: bool = False) -> bool:
        """Queue a write unless one for its lane is queued or running (a first write for a pool
        that has variants is skipped, and so is one that failed less than RETRY_AFTER ago unless
        `retry`: a picker polling /pools never asks a failing model again and again). Returns
        whether it was queued. A pool whose writer gave an empty or refused turn again after its
        restart is never queued again (More like these alone asks it)."""
        if job.key in self._as_written and not retry:
            return False
        job.asked = job.asked or retry
        if job.role == "first" and self.first_written(job.key):
            return False
        if job.role == "early" and (self.store.has(job.key) or job.key in self._early):
            return False   # asked once: a failed one leaves the first write to come as it was
        with self._lock:
            if job.lane in self._inflight or any(j.lane == job.lane for j in self._queued):
                return False
            if job.role == "early":
                self._early.add(job.key)
            if job.role == "first":
                failed = self._failed.get(job.key)
                if failed is not None and not retry and time.time() - failed[1] < RETRY_AFTER:
                    return False
                self._failed.pop(job.key, None)
            loop = self.loop
            if loop is None or loop.is_closed():
                self._queued.append(job)
                return True
            self._inflight[job.lane] = None   # held until it starts on the loop
        loop.call_soon_threadsafe(self._start, job)
        return True

    def _start(self, job: Job) -> None:
        fut = asyncio.ensure_future(self._guarded(job))
        with self._lock:
            self._inflight[job.lane] = fut
        fut.add_done_callback(lambda f, k=job.lane: self._done(k, f))

    def _done(self, key: str, fut: Any) -> None:
        with self._lock:
            if self._inflight.get(key) is fut:
                del self._inflight[key]
        self.store._notify_pool_changed(key.split("|")[0])
        if not self.is_active():
            _evict_idle_roots()

    async def _guarded(self, job: Job) -> List[str]:
        while not job.high and self._paused():
            await asyncio.sleep(YIELD_POLL)
        try:
            return await self.run(job)
        except Exception as e:   # one pool failing never stops the others
            log.warning(f"[variants] writing pool {job.key} failed: {type(e).__name__}")
            if job.role == "first":
                self._failed[job.key] = (str(e)[:200] or type(e).__name__, time.time())
            return []

    def _paused(self) -> bool:
        try:
            return bool(self.paused())
        except Exception:
            return False

    # -- the writes
    def gate(self, job: Job) -> Callable[[int], Any]:
        """The cap on streams a job's turns run in, by priority (Job.rank, then the turn's index
        in its write, so four new slots each stream their first turn in the first wave)."""
        if self._gate is None:
            self._gate = CallGate(limit=self._streams)
        g = self._gate
        return lambda i: g.slot((job.rank, i), urgent=job.urgent)

    @contextlib.asynccontextmanager
    async def _turn(self, job: Job, i: int):
        """A pool's one turn at a time: the most urgent waiting turn of its session goes next,
        then the turn takes its place under the profile's cap on streams."""
        g = self._turns.get(job.key)
        if g is None:
            g = self._turns[job.key] = CallGate(limit=1, extra=0)
        try:
            async with g.slot((job.rank, i)):
                async with self.gate(job)(i):
                    yield
        finally:
            if g.idle and self._turns.get(job.key) is g:
                del self._turns[job.key]

    def _room(self, job: Job, out: Sequence[str], n: int) -> bool:
        """Room for one more variant as it lands: under MAX_POOL (another lane may have filled it
        meanwhile) and within what this write asked for. More like these, which the user asked
        for, may pass the cap by its own batch."""
        if len(out) >= n:
            return False
        return job.role == "more" or len(self.store.variants(job.key)) < MAX_POOL

    def _record(self, job: Job, batch: int, **kw: Any) -> Dict[str, Any]:
        return {"batch": batch, "role": job.role, "version": VARIANTS_VERSION, "at": time.time(), "model": job.model,
                **kw}

    def _tally(self, job: Job, batch: int, turn: Turn, *, logged: bool, restarted: bool) -> Dict[str, Any]:
        return self._record(job, batch, words=job.slot.words, category=job.slot.category, keep=job.slot.keep(),
                            pinned=job.pins.to_dict(), variants=[], asked=turn.asked, kept=len(turn.variants),
                            dropped=dict(turn.dropped), repairs=turn.repairs, ideas=turn.ideas,
                            seconds=turn.seconds, first=turn.first, streamed=turn.streamed, logged=logged,
                            restarted=restarted, **({"error": turn.error} if turn.error else {}),
                            **({"descents": dict(turn.descents)} if turn.descents else {}),
                            **({"unseeded": dict(turn.unseeded)} if turn.unseeded else {}))

    def _quota(self, job: Job, have: Sequence[Dict[str, Any]]) -> int:
        """How many variants a write asks for."""
        if job.role == "early":
            return TURN
        if job.role == "first":
            return max(TURN, job.slot.n - len(have))
        if job.role == "more":
            return TOPUP
        return min(TOPUP, MAX_POOL - len(have))

    async def _wait_early(self, job: Job) -> None:
        """An unseeded opening turn in flight lands first, so the first write continues its session."""
        while True:
            with self._lock:
                held = f"{job.key}|early" in self._inflight
                early = self._inflight.get(f"{job.key}|early")
            if not held:
                return
            if early is None:   # queued, not started yet
                await asyncio.sleep(0)
                continue
            with contextlib.suppress(Exception):
                await asyncio.shield(early)
            return

    async def run(self, job: Job) -> List[str]:
        """One write for one pool: turns of TURN in the pool's session, each variant stored the
        moment it is checked. A turn that keeps under half of what it asked for never joins the
        log; the session is asked again once from a fresh first turn with fresh seeds, and a
        second such turn ends the write (the slot stands as it is, asked again later). A first
        write still under MIN_POOL after its planned turns asks up to MORE_TURNS more; one left
        short draws what it has and is asked again once after RETRY_AFTER. Returns the new
        variants' texts."""
        with self._lock:
            self._active_runs += 1
        try:
            return await self._run_job(job)
        finally:
            with self._lock:
                self._active_runs -= 1
            if not self.is_active():
                _evict_idle_roots()

    async def _run_job(self, job: Job) -> List[str]:
        if job.role == "early" and self.store.has(job.key):
            return []
        if job.role == "first":
            await self._wait_early(job)
            if self.first_written(job.key):
                return []
            if any(b.get("role") == "first" and b.get("variants") for b in self.store.batches(job.key)):
                self._thin.add(job.key)   # a short first write, asked again once: its session goes on
        # An opening turn has the seeds its job carries: none but what the minors rules tell its
        # writer (fluent.early_job), or a person's narrowed so far.
        seeds = job.seeds.pinned(job.pins)
        opened_seeded = job.role != "early" or seeds != Seeds(young=seeds.young)
        have = self.store.variants(job.key)
        n = self._quota(job, have)
        if n <= 0:
            return []
        cores = [str(v["seeds"]["core"]) for v in have if (v.get("seeds") or {}).get("core")]
        base = len(self.store.batches(job.key))
        v_write = variety_bucket(job.variety)
        use_fork = bool(job.scope_key) and ((self.ask is _ask and ASK is ask_writer) or self.ask is ask_writer)
        drawn_all = draw_seeds(random.Random(f"{job.key}|{base}"), seeds, n, job.slot.words, cores, variety=v_write)
        parts = [drawn_all] if use_fork else split(drawn_all, TURN)
        out: List[str] = []
        restarted, again_note = False, ""
        restart_after_empty, restart_at = False, -1   # the restart follows an empty turn; the turn it is
        fresh = False
        more = 0
        asked = 0
        i = 0
        turn_ask: Ask = self.ask
        stale_session = False
        if use_fork:
            from prompt_programs import session as fluent_session
            slot_words = str(getattr(job.slot, "words", "") or "").strip()
            slot_preview = (slot_words[:32] + "…") if len(slot_words) > 32 else slot_words
            fork_label = f"Write variants ({job.role}): {slot_preview}" if slot_preview else f"Write variants ({job.role})"

            async def _checked_fork_stream(messages: Any, project_id: Optional[int] = None,
                                           max_tokens: int = 1500, **kwargs: Any):
                nonlocal stale_session
                prompt_text = ""
                if isinstance(messages, list) and messages:
                    prompt_text = str(messages[-1].get("content") or "")
                elif isinstance(messages, str):
                    prompt_text = messages
                allow_whole = bool(kwargs.pop("allow_whole_fallback", False))
                try:
                    # Closed here, in the task reading it, the moment this ends (a cut top-up too):
                    # left to the garbage collector, the fork would finish in another task, its
                    # plan turn still held after the cut returned.
                    async with contextlib.aclosing(fluent_session.stream_slot_fork(
                        str(job.scope_key),
                        job.key,
                        prompt_text,
                        profile_id=job.profile_id or self.store.profile_id,
                        project_id=project_id,
                        expected_session_id=job.session_id,
                        max_tokens=max_tokens,
                        temperature=kwargs.get("temperature"),
                        op="variant_write",
                        label=fork_label,
                        allow_whole_fallback=allow_whole,
                    )) as fork_stream:
                        async for delta in fork_stream:
                            yield delta
                except fluent_session.StaleSessionError:
                    stale_session = True
                    raise

            async def _checked_fork_ask(messages: Any, project_id: Optional[int] = None,
                                        max_tokens: int = 1500, **kwargs: Any) -> str:
                chunks: List[str] = []
                async with contextlib.aclosing(_checked_fork_stream(
                    messages,
                    project_id=project_id,
                    max_tokens=max_tokens,
                    allow_whole_fallback=True,
                    **kwargs,
                )) as whole_stream:
                    async for delta in whole_stream:
                        chunks.append(delta)
                return "".join(chunks)

            _checked_fork_ask.stream = _checked_fork_stream  # type: ignore[attr-defined]
            turn_ask = _checked_fork_ask
        while i < len(parts) or (job.role == "first" and more < MORE_TURNS
                                 and len(self.store.variants(job.key)) < MIN_POOL):
            if use_fork and job.session_id:
                from prompt_programs import session as fluent_session
                eff_profile = job.profile_id or self.store.profile_id
                if not await fluent_session.is_session_live(
                    str(job.scope_key),
                    job.session_id,
                    profile_id=eff_profile,
                ):
                    forwarded = fluent_session.rollover_target(
                        str(job.scope_key),
                        job.session_id,
                        profile_id=eff_profile,
                    )
                    if forwarded:
                        job.session_id = forwarded
                    else:
                        stale_session = True
                        break
            if i == len(parts):
                # Short of MIN_POOL after its planned turns (repeats, drops): one more turn, a few times.
                more += 1
                n = max(n, len(out) + TURN)
                extra = draw_seeds(random.Random(f"{job.key}|{base}|more{more}"), seeds, TURN, job.slot.words, cores,
                                   variety=v_write)
                parts = parts + [extra]
            part = parts[i]
            async with self._turn(job, i):
                if not self._room(job, out, n):
                    break
                if job.key in self._as_written and job.role != "more" and not job.asked:
                    break   # stood as written while this write waited its turn: it asks nothing more
                if job.role == "top_up" and not job.pins and i > 0 and \
                        len(self.store.variants(job.key)) - len(have) - len(out) >= n - len(out):
                    break   # More like these went ahead and wrote at least what this top-up had left
                if use_fork and job.session_id:
                    from prompt_programs import session as fluent_session
                    eff_profile = job.profile_id or self.store.profile_id
                    if not await fluent_session.is_session_live(
                        str(job.scope_key),
                        job.session_id,
                        profile_id=eff_profile,
                    ):
                        forwarded = fluent_session.rollover_target(
                            str(job.scope_key),
                            job.session_id,
                            profile_id=eff_profile,
                        )
                        if forwarded:
                            job.session_id = forwarded
                        else:
                            stale_session = True
                            break
                removed = list(self.store.removed(job.key))
                pool = self.store.variants(job.key)
                seen = {_norm(v["text"]) for v in pool} | set(removed)
                batch = base + asked   # one label per turn asked, restarts and extra turns too
                asked += 1
                turn_written: List[str] = []

                def landed(v: Dict[str, Any], batch: int = batch, written: List[str] = turn_written) -> bool:
                    if not self._room(job, out, n):
                        return False
                    self.store.append(job.key, self._record(job, batch, turn=i, variants=[v]))
                    out.append(v["text"])
                    written.append(v["text"])
                    return True
                # A background top-up's turn gives its pool to More like these the moment it comes
                # (more()): what closed is kept, and More's turn starts at once.
                cut = asyncio.Event() if job.role == "top_up" and not job.pins else None
                if cut is not None:
                    self._cuts[job.key] = cut
                lost = False
                if use_fork:
                    eff_profile = job.profile_id or self.store.profile_id
                    fork_rec = fluent_session.slot_fork_state(
                        str(job.scope_key),
                        job.key,
                        profile_id=eff_profile,
                        session_id=job.session_id,
                    )
                    prior_turns = int(fork_rec.get("turn_count") or 0) if fork_rec else 0
                    if prior_turns > 0:
                        a = len(pool) + 1
                        user_text = fork_more_turn(
                            job.slot,
                            part,
                            a,
                            seeds,
                            fixed=str((fork_rec or {}).get("fixed") or ""),
                            again=again_note if restarted else "",
                            variety=v_write,
                        )
                        if await fluent_session.rollover_slot_fork_if_needed(
                            str(job.scope_key),
                            job.key,
                            user_text,
                            profile_id=eff_profile,
                            project_id=job.project_id,
                            session_id=job.session_id,
                        ):
                            prior_turns = 0
                    if prior_turns <= 0:
                        a = 1
                        user_text = fork_first_turn(
                            job.slot,
                            part,
                            seeds,
                            have=[v["text"] for v in pool][-HAVE_SHOWN:],
                            again=again_note if restarted else "",
                            variety=v_write,
                        )
                    sent = [{"role": "user", "content": user_text}]
                    try:
                        turn = await write_turn(job.slot, part, sent, ask=turn_ask, a=a, project_id=job.project_id,
                                                seen=seen, landed=landed, cut=cut, variety=v_write)
                    finally:
                        if cut is not None and self._cuts.get(job.key) is cut:
                            del self._cuts[job.key]
                    if stale_session:
                        log.info(f"[variants] pool {job.key}: originating Fluent session ended; stopping writer job")
                        break
                    fork_rec = fluent_session.slot_fork_state(
                        str(job.scope_key),
                        job.key,
                        profile_id=job.profile_id or self.store.profile_id,
                        session_id=job.session_id,
                    )
                    if fork_rec is not None and turn.fixed and not fork_rec.get("fixed"):
                        fork_rec["fixed"] = turn.fixed
                    self.calls += 1
                    logged = turn.passed
                    if logged:
                        fresh = False
                else:
                    stored = Session.of(self.store.session(job.key))
                    session = Session() if fresh else stored
                    thread = llm_threads.Thread.of(session.thread)
                    if fresh and stored.thread:
                        llm_threads.end_data(stored.thread)   # the session starts again: so does its plan thread
                        stored.thread = {}
                        self.store.save_session(job.key, stored.to_dict())
                    cfg = await self._config(job)
                    if session.open and cfg is not None and \
                            not thread.continues(cfg, restart=session.long):
                        # On a plan whose session for this log ended (lost, another model, or long enough
                        # that a message list would be compacted): a fresh first turn over the pool, as
                        # after a restart, never the log replayed.
                        thread.end()
                        session = Session()
                    resumed = thread.held
                    a = len(session.texts) + 1
                    if session.open:
                        user = {"role": "user", "content": more_turn(part, a, seeds, unseeded_start=not session.seeded,
                                                                         fixed=session.fixed, variety=v_write,
                                                                         slot=job.slot)}
                        sent = session.sent(user["content"], removed)
                    else:   # a session's opening, or a fresh one over a pool that has variants already
                        a = 1
                        sent = first_turn(job.slot, part, seeds, have=[v["text"] for v in pool][-HAVE_SHOWN:],
                                          again=again_note if restarted else "", variety=v_write)
                        user = sent[1]
                    try:
                        with llm_threads.using(thread):
                            turn = await write_turn(job.slot, part, sent, ask=self.ask, a=a, project_id=job.project_id,
                                                    seen=seen, landed=landed, cut=cut, variety=v_write)
                        lost = resumed and not thread.held   # the plan couldn't resume the pool's session
                    finally:
                        if cut is not None and self._cuts.get(job.key) is cut:
                            del self._cuts[job.key]
                    self.calls += 1
                    kept = turn.variants
                    logged = turn.passed
                    if logged:
                        if not session.open:
                            session = Session(messages=[dict(sent[0])], seeded=opened_seeded,
                                              restarts=session.restarts + int(restarted))
                        session.log(dict(user), reply_text(kept, a, turn.rejected), [v["text"] for v in kept])
                        session.fixed = session.fixed or turn.fixed   # the writer's own first "fixed" line, quoted back later
                        if opened_seeded:
                            session.seeded = True   # what an unseeded opening lacked has been shown now
                        session.thread = thread.to_dict()
                        self.store.save_session(job.key, session.to_dict())
                        fresh = False
                    elif thread.held or resumed:
                        # The plan's session holds a reply the log leaves out: it ends, and the log's next
                        # turn on that plan opens a fresh one over the pool.
                        thread.end()
                        if stored.open and stored.thread:
                            stored.thread = {}
                            self.store.save_session(job.key, stored.to_dict())
                self.store.append(job.key, self._tally(job, batch, turn, logged=logged, restarted=restarted))
                if logged:
                    self._as_written.pop(job.key, None)
            if turn_written:
                self._schedule_prescore(job, turn_written)
            if turn.error == CUT:
                log.info(f"[variants] a top-up of pool {job.key} gave way to More like these, "
                         f"keeping {len(turn.variants)}")
                break   # More writes now; a later draw tops up again when one is due
            if not logged and lost:
                # The plan lost this pool's session before the turn began: the same turn again from
                # a fresh first turn over the pool (not a restart: nothing was written wrong).
                log.info(f"[variants] pool {job.key}: its plan session couldn't be resumed; opening a new one")
                fresh = True
                continue
            if not logged:
                if restarted or job.role == "early":   # an unseeded opening is asked once; the first write follows
                    if job.role == "early":
                        log.info(f"[variants] an early turn for pool {job.key} kept {len(turn.variants)}")
                        break
                    if turn.error == EMPTY and restart_after_empty and asked == restart_at:
                        # An empty or refused reply, and its restart too: asking again only repeats it, so
                        # the slot stands as its words and no top-up or later first write asks again.
                        self._as_written[job.key] = "the writer gave no reply (empty or refused)"
                        log.info(f"[variants] pool {job.key}: the writer's turn came back empty or refused "
                                 f"after its restart; it stands as written and isn't asked again")
                        break
                    log.info(f"[variants] pool {job.key}: a second turn kept under half; it stands as it is")
                    break
                # Not appended. Once more from a fresh first turn (or conversational follow-up on a persistent fork)
                # with fresh seeds for what is left, told what went wrong when it is something the writer can mend.
                restarted, fresh = True, True
                restart_after_empty, restart_at = turn.error == EMPTY, asked + 1
                again_note = retry_note(job.slot, dict(turn.dropped), seeds)
                left = sum(len(p.specs) for p in parts[i:])
                again = draw_seeds(random.Random(f"{job.key}|{base}|again"), seeds, left, job.slot.words, cores,
                                   variety=v_write)
                parts = parts[:i] + ([again] if use_fork else split(again, TURN))
                log.info(f"[variants] pool {job.key}: a turn kept {len(turn.variants)} of {turn.asked} "
                         f"({turn.error or dict(turn.dropped)}); starting its session again")
                continue
            i += 1
        if not stale_session and job.role == "first" and not self.first_written(job.key):
            why = "nothing usable"
            last = [b for b in self.store.batches(job.key) if "asked" in b][-2:]
            if last:
                why = "; ".join(dict.fromkeys(str(b.get("error") or ", ".join(b.get("dropped") or {}) or "nothing usable")
                                              for b in last))
            if not self.store.variants(job.key):
                self._failed[job.key] = (why[:200], time.time())
                log.info(f"[variants] pool {job.key} stands as written: {why[:200]}")
            else:   # short: it draws from what it has and is asked again after RETRY_AFTER (submit)
                self._failed[job.key] = (f"thin: {why}"[:200], time.time())
                log.info(f"[variants] pool {job.key} kept only {len(self.store.variants(job.key))}; "
                         f"asked again later: {why[:200]}")
        return out

    async def more(self, job: Job) -> List[str]:
        """More like these: TOPUP more, awaited. Its turns go next in the pool's session, ahead of
        any background turn, so it is told everything the session wrote. A background top-up's
        turn streaming then is cut (its closed variants kept, the turn tallied with error CUT,
        as a stalled one is) and that top-up ends, so More never waits for it to finish."""
        job.role = "more"
        while True:
            with self._lock:
                held = job.lane in self._inflight
                running = self._inflight.get(job.lane)
            if not held:
                break
            if running is None:   # queued, not started yet
                await asyncio.sleep(0)
                continue
            with contextlib.suppress(Exception):
                return await asyncio.shield(running)   # the same More, asked twice: one batch
        cut = self._cuts.get(job.key)
        if cut is not None:   # a background top-up is streaming in this pool: it stops at once
            cut.set()
        fut = asyncio.ensure_future(self.run(job))
        with self._lock:
            self._inflight[job.lane] = fut
        fut.add_done_callback(lambda f, k=job.lane: self._done(k, f))
        return await fut

    def picked(self, job: Job, choice: Choice) -> bool:
        """Seeds the user just picked that fewer than MIN_MATCH variants match: write a batch with
        them now, at high priority (meanwhile the draws take the few matches, or stand as the words
        with a single picked descent). Call it when a choice arrives (/pools, a generation).
        Returns whether a batch was queued."""
        if not choice.pins or choice.values or choice.off or choice.as_written:
            return False
        pool = self.store.variants(job.key)
        if not pool or len(drawable(pool, choice)) >= MIN_MATCH or len(pool) >= MAX_POOL:
            return False   # no pool yet (its first write is coming), enough match already, or full
        job.role, job.pins = "top_up", choice.pins
        return self.submit(job)

    def drew(self, job: Job, pick: Pick, variants: Optional[Sequence[Dict[str, Any]]] = None,
             choice: Optional[Choice] = None) -> bool:
        """Count a shipped draw and start a top-up when one is due (`job` says how to write it).
        Returns whether a top-up was queued. Never raises."""
        try:
            choice = choice or Choice()
            uses = self.store.mark_used(job.key, [pick.text]) if pick.counted and pick.text else self.store.uses(job.key)
            pool = list(variants) if variants is not None else self.store.variants(job.key)
            if not pool or not due(pool, uses, choice):
                return False
            job.role, job.pins = "top_up", choice.pins
            return self.submit(job)
        except Exception as e:
            log.warning(f"[variants] counting a draw of {job.key} failed: {e}")
            return False

    def _job_template(self, job: Job) -> Tuple[str, str]:
        label = job.label or job.slot.words
        if job.template:
            return label, job.template
        s0, s1 = job.slot.span
        p = job.slot.prompt
        if 0 <= s0 < s1 <= len(p):
            raw = p[:s0] + f"[{label}]" + p[s1:]
        else:
            raw = p
        from prompt_programs.program import realized_text
        sentinel = "STIMMA_PRESCORE_SLOT_TOK"
        masked = raw.replace(f"[{label}]", sentinel, 1) if f"[{label}]" in raw else raw
        tmpl = realized_text(masked).replace(sentinel, f"[{label}]")
        return label, tmpl

    def _schedule_prescore(self, job: Job, texts: Sequence[str]) -> None:
        """Kick off background local-ONNX pre-scoring for newly written variants when the local
        ONNX judge is already loaded. Never triggers downloads, never calls an LLM, never blocks."""
        if not texts:
            return
        try:
            from prompt_programs import fix
            judge = fix.ready_onnx_judge()
        except Exception:
            return
        if judge is None:
            return
        label, tmpl = self._job_template(job)
        if not tmpl or f"[{label}]" not in tmpl:
            return
        mode = "one" if job.slot.one else "kind"
        batch_texts = list(texts)

        async def _go() -> None:
            try:
                await asyncio.to_thread(
                    fix.prescore_pool,
                    self.store,
                    job.key,
                    label=label,
                    about=job.slot.words,
                    template=tmpl,
                    user_prompt=job.slot.prompt,
                    mode=mode,
                    judge=judge,
                    texts=batch_texts,
                )
            except Exception as e:
                log.debug(f"[variants] background pre-score of {job.key} failed: {e}")

        try:
            task = asyncio.ensure_future(_go())
        except RuntimeError:
            return
        with self._lock:
            self._prescore.add(task)

        def _prescore_done(done_task: Any) -> None:
            with self._lock:
                self._prescore.discard(done_task)
            if not self.is_active():
                _evict_idle_roots()

        task.add_done_callback(_prescore_done)

    async def drain(self) -> None:
        """Wait for every queued and running write and background ONNX pre-scoring (tests, scripts)."""
        if self.loop is None:
            self.attach()
        while True:
            with self._lock:
                held = list(self._inflight.values())
                prescore = list(self._prescore)
            if not held and not prescore:
                return
            running = [f for f in held if f is not None] + prescore
            if running:
                await asyncio.gather(*running, return_exceptions=True)
            await asyncio.sleep(0)


# --------------------------------------------------------------------------- per profile

_stores: "OrderedDict[str, VariantStore]" = OrderedDict()
_writers: "OrderedDict[str, PoolWriter]" = OrderedDict()
# What a profile's writer asks: the app's chat model (tests replace it, so no write reaches a model).
ASK: Ask = ask_writer


class _Ask:
    """The profile writers' `ask`: whatever ASK is now, streamed where it can stream."""

    async def __call__(self, *args: Any, **kwargs: Any) -> str:
        return await ASK(*args, **kwargs)

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        stream = getattr(ASK, "stream", None)
        if stream is None:
            from llm_http import StreamUnsupported
            raise StreamUnsupported("whole replies only")
        return stream(*args, **kwargs)


_ask = _Ask()

def store_for(profile_id: Optional[str]) -> VariantStore:
    import app_dirs
    from core.profile_context import get_current_profile
    pid = profile_id or get_current_profile()
    root = app_dirs.get_profile_dir(pid) / "prompt_programs" / "variants"
    key = str(root)
    with _VARIANT_ROOTS_LOCK:
        s = _stores.get(key)
        if s is None:
            live_writer = _LIVE_WRITERS.get(key)
            if live_writer is not None:
                s = live_writer.store
                _stores[key] = s
                _VARIANT_ROOTS[key] = s._state
            else:
                s = _stores[key] = VariantStore(root, profile_id=pid)
        if s.profile_id is None:
            s.profile_id = pid
        _touch_lru(_stores, key)
        _touch_lru(_VARIANT_ROOTS, key)
        _evict_idle_roots_locked(protect=key)
        return s


def writer_for(profile_id: Optional[str]) -> PoolWriter:
    with _VARIANT_ROOTS_LOCK:
        store = store_for(profile_id)
        key = str(store.root)
        w = _writers.get(key)
        if w is None:
            live = _LIVE_WRITERS.get(key)
            if live is not None:
                w = live
                _writers[key] = w
                _stores[key] = w.store
                _VARIANT_ROOTS[key] = w.store._state
            else:
                from prompt_programs.slots import preparing
                w = _writers[key] = PoolWriter(store, ask=_ask, paused=preparing)
        _LIVE_WRITERS[key] = w
        _touch_lru(_writers, key)
        _touch_lru(_stores, key)
        _touch_lru(_VARIANT_ROOTS, key)
        _evict_idle_roots_locked(protect=key)
    try:
        w.attach()
    except RuntimeError:
        pass   # no running loop here: writes wait until an async caller attaches one
    return w


__all__ = ["AUTO_QUARANTINE_REJECTIONS", "CallGate", "Choice", "Job", "MAX_POOL", "MIN_MATCH", "POOL_VERSION",
           "PRESCORE_QUARANTINE_CUT", "Pick", "PoolWriter", "QUARANTINE_MIN_POOL", "RETRY_AFTER", "STREAMS",
           "TOPUP_AT", "VariantStore", "drawable", "due", "in_pool", "in_pool_years", "matches", "person_pickers",
           "pick", "pool_key", "store_for", "writer_for"]
