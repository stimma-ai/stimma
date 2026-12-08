"""Where a profile's vocabulary comes from.

The vocabulary's source of truth is the first-party stimma-essentials stimpack (`vocab/` in the
stimma-skills repo). The app bundles a pinned snapshot of it (prompt_programs/vocab/, written by
`stimma vocab sync`), so lockdown, offline, headless and test installs, and a profile whose user
removed essentials, still have the lists.

A profile's base vocabulary is chosen whole, never mixed file by file:

1. essentials in the dev stimpacks dir (`stimma stimpacks dev`), when its `vocab/` has a manifest
   and loads: edits are live (re-checked every RECHECK_SECONDS);
2. essentials installed in the profile, when its manifest's `schema` is one this app reads, its
   `release` is at least the bundled one's, its `tree_sha` matches the files on disk (a partial
   copy can't), and it loads with no problem;
3. the bundled snapshot, otherwise.

Every directory in STIMMA_VOCAB_ROOTS (separated like PATH) is added after the base, for
development and evals. Loaded vocabularies are shared between profiles whose roots are the same
content. stimpacks._invalidate_cache drops a profile's choice when a pack is installed, updated
or removed.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = 1                      # the vocabulary file format this app reads (manifest "schema")
MANIFEST, SOURCE = "manifest.json", "SOURCE.json"   # a root's own files, not lists
PACK = "stimma-essentials"      # the pack whose vocab/ is the base
VOCAB_DIR = "vocab"
ROOTS_ENV = "STIMMA_VOCAB_ROOTS"
RECHECK_SECONDS = 2.0           # how often a profile's sources are re-stat'd


def data_files(root: Path) -> List[Path]:
    """The files a vocabulary root's tree hash covers: every JSON file but the manifest and SOURCE."""
    return [p for p in sorted(root.rglob("*.json")) if p.relative_to(root).as_posix() not in (MANIFEST, SOURCE)]


def tree_sha(root: Path) -> str:
    h = hashlib.sha256()
    for p in data_files(root):
        h.update(p.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def read_manifest(root: Path) -> Optional[Dict[str, Any]]:
    try:
        d = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _bundled() -> Path:
    from prompt_programs.vocab import ROOT
    return ROOT


def bundled_release() -> int:
    m = read_manifest(_bundled()) or {}
    return int(m.get("release") or 0)


def extra_roots() -> Tuple[Path, ...]:
    return tuple(Path(x).expanduser() for x in os.environ.get(ROOTS_ENV, "").split(os.pathsep) if x.strip())


def current_profile() -> Optional[str]:
    """The profile in context. Outside one, the server's default profile once the server has its
    registry; never config's default in a bare process (tests, evals), which would touch a real data dir."""
    from core.profile_context import _thread_local, profile_context
    pid = profile_context.get() or getattr(_thread_local, "profile_id", None)
    if pid:
        return pid
    import sys
    reg = sys.modules.get("database_registry")
    if reg is None or getattr(reg, "_registry", None) is None:
        return None
    try:
        from core.profile_context import get_current_profile
        return get_current_profile()
    except Exception:
        return None


def _dev_pack_vocab() -> Optional[Path]:
    import sys
    cfg = sys.modules.get("config")
    if cfg is None or getattr(cfg, "settings", None) is None:
        return None   # config not loaded: a bare process (tests, evals) never creates one here
    try:
        from agent.v2.stimpacks import _dev_stimpacks_dir
        d = _dev_stimpacks_dir()
    except Exception:
        return None
    return d / PACK / VOCAB_DIR if d else None


def _installed_pack_vocab(profile_id: str) -> Optional[Path]:
    try:
        from app_dirs import get_profile_dir
        return get_profile_dir(profile_id) / "stimpacks" / PACK / VOCAB_DIR
    except Exception:
        return None


def _stat(p: Path) -> Tuple[Any, ...]:
    try:
        s = p.stat()
        return (s.st_ino, s.st_mtime_ns, s.st_size)
    except OSError:
        return ()


def _tree_stat(root: Path) -> Tuple[Any, ...]:
    """Every file's stat: a live tree (dev, an env root) has no stamped hash to go by."""
    if not root.is_dir():
        return ()
    return tuple((p.relative_to(root).as_posix(), *_stat(p)) for p in sorted(root.rglob("*.json")))


@dataclass(frozen=True)
class Base:
    root: Path
    source: str        # "dev" | "installed" | "bundled"
    release: int
    reason: str = ""   # why a dev or installed copy wasn't used, when it wasn't


_lock = threading.RLock()
_choices: Dict[str, Tuple[float, Tuple[Any, ...], Any, Any]] = {}   # profile -> (checked at, fingerprint, its Vocabulary, the shared one)
_loaded: Dict[Tuple[Any, ...], Any] = {}                        # content key -> Vocabulary, shared by profiles
_logged: set = set()
_validated: Dict[Tuple[Any, ...], Optional[str]] = {}           # (root, stat of manifest) -> rejection reason


def _log_once(key: Tuple[Any, ...], msg: str) -> None:
    if key in _logged:
        return
    _logged.add(key)
    from core.logging import get_logger
    get_logger(__name__).warning(msg)


def _fingerprint(profile_id: Optional[str]) -> Tuple[Any, ...]:
    dev = _dev_pack_vocab()
    inst = _installed_pack_vocab(profile_id) if profile_id else None
    return (str(dev or ""), _tree_stat(dev) if dev else (),
            str(inst or ""), _stat(inst) if inst else (), _stat(inst / MANIFEST) if inst else (),
            tuple((str(r), _tree_stat(r)) for r in extra_roots()))


class _Reject(Exception):
    pass


def usable(v: Any) -> None:
    """Raise _Reject unless a loaded tree has what Fluent needs of a base."""
    from prompt_programs.vocab import AGE_LIST
    if not (v.leaves and v.kinds and v.tables and v.get(AGE_LIST) is not None):
        raise _Reject("it lacks lists, kinds, tables or the age list a base needs")


def _check_installed(root: Path, need_release: int) -> Dict[str, Any]:
    """The installed copy's manifest, or _Reject with why it can't be the base. Cached by stat
    (an install or update replaces the directory, so the manifest changes with it)."""
    m = read_manifest(root)
    key = (str(root), _stat(root), _stat(root / MANIFEST), json.dumps(m, sort_keys=True), need_release)
    if key not in _validated:
        if m is None:
            why: Optional[str] = "no readable vocab/manifest.json"
        elif not isinstance(m.get("schema"), int) or m["schema"] > SCHEMA:
            why = f"schema {m.get('schema')!r} is newer than this app reads ({SCHEMA})"
        elif not isinstance(m.get("release"), int) or m["release"] < need_release:
            why = f"release {m.get('release')!r} is older than the bundled {need_release}"
        elif not isinstance(m.get("tree_sha"), str) or m["tree_sha"] != tree_sha(root):
            why = "its files don't match its manifest's tree_sha (a partial or edited copy)"
        else:
            why = None
        _validated[key] = why
    if _validated[key] is not None:
        raise _Reject(_validated[key])
    return m or {}


def _load(root: Path, extras: Tuple[Path, ...], key: Tuple[Any, ...], manifest: Optional[Dict[str, Any]] = None):
    """The tree loaded from root and the extras, shared by key. With the `manifest` that passed
    the checks, the files and manifest must be unchanged after the load, so an update landing
    mid-read is never cached under the old hash."""
    from prompt_programs.vocab import load
    v = _loaded.get(key)
    if v is None:
        v = load((root, *extras))
        usable(load((root,)) if extras else v)   # the base itself, not what the extras add
        if manifest is not None and (read_manifest(root) != manifest or tree_sha(root) != manifest["tree_sha"]):
            raise _Reject("it changed while loading")
        _loaded[key] = v
    return v


def _choose(profile_id: Optional[str]) -> Tuple[Base, Any]:
    """The profile's base and its vocabulary: the first base candidate that passes and loads, then the extras."""
    extras = extra_roots()
    extra_key = tuple((str(r), _tree_stat(r)) for r in extras)
    bundled_rel = bundled_release()
    tried: List[str] = []
    dev = _dev_pack_vocab()
    if dev is not None and dev.is_dir():
        try:
            m = read_manifest(dev)
            if m is None:
                raise _Reject("no vocab/manifest.json")
            rel = m.get("release")
            base = Base(dev, "dev", rel if isinstance(rel, int) else 0)
            return base, _load(dev, extras, ("dev", str(dev), _tree_stat(dev), extra_key))
        except Exception as e:
            why = str(e) if isinstance(e, _Reject) else f"doesn't load ({e})"
            tried.append(f"dev: {why}")
            _log_once(("dev", str(dev), why), f"[vocab] dev {PACK} vocabulary at {dev} not used: {why}")
    inst = _installed_pack_vocab(profile_id) if profile_id else None
    if inst is not None and inst.is_dir():
        try:
            m = _check_installed(inst, bundled_rel)
            base = Base(inst, "installed", int(m["release"]))
            return base, _load(inst, extras, ("sha", m["tree_sha"], extra_key), manifest=m)
        except Exception as e:
            why = str(e) if isinstance(e, _Reject) else f"doesn't load ({e})"
            tried.append(f"installed: {why}")
            _log_once((profile_id, str(inst), why), f"[vocab] {PACK} vocabulary in profile {profile_id} not used: {why}")
    elif profile_id:
        tried.append(f"installed: {PACK} has no vocabulary in this profile")
    base = Base(_bundled(), "bundled", bundled_rel, "; ".join(tried))
    return base, _load(base.root, extras, ("bundled", extra_key))


def vocabulary_for(profile_id: Optional[str] = None):
    """The vocabulary for a profile (default: the one in context), re-checked at most every
    RECHECK_SECONDS."""
    pid = profile_id if profile_id is not None else current_profile()
    k = pid or ""
    now = time.monotonic()
    got = _choices.get(k)
    if got is not None and now - got[0] < RECHECK_SECONDS:
        return got[2]
    with _lock:
        got = _choices.get(k)
        now = time.monotonic()
        if got is not None and now - got[0] < RECHECK_SECONDS:
            return got[2]
        fp = _fingerprint(pid)
        if got is not None and got[1] == fp:
            _choices[k] = (now, fp, got[2], got[3])
            return got[2]
        base, v = _choose(pid)
        out = replace(v, base={"from": base.source, "release": base.release, "reason": base.reason})
        prev = got[2].base if got is not None else None
        if prev != out.base:
            from core.logging import get_logger
            get_logger(__name__).info(f"[vocab] profile {pid or '-'}: {base.source} vocabulary, release {base.release} ({out.version})")
        _choices[k] = (now, fp, out, v)
        if len(_loaded) > 8:   # old dev edits and replaced installs
            live = {id(c[3]) for c in _choices.values()}
            for key in [key for key, val in _loaded.items() if id(val) not in live]:
                _loaded.pop(key, None)
        return out


def invalidate(profile_id: Optional[str] = None) -> None:
    """Re-choose a profile's vocabulary (every profile's with None) on its next use."""
    with _lock:
        if profile_id:
            _choices.pop(profile_id, None)
        else:
            _choices.clear()
            _loaded.clear()
            _validated.clear()
