"""Release and sync Fluent's vocabulary (`stimma vocab ...`).

The source of truth is stimma-essentials' `vocab/` in the stimma-skills repo; the app's
prompt_programs/vocab/ is a pinned snapshot of it.

    python -m prompt_programs.vocab_tool check [ROOT]     # loads strictly, manifest matches its files
    python -m prompt_programs.vocab_tool release [ROOT]   # in the pack: stamp tree_sha, bump release if it changed
    python -m prompt_programs.vocab_tool sync [ROOT]      # copy the pack's vocab/ into the app's snapshot

ROOT defaults to the sibling stimma-skills checkout's stimma-essentials/vocab.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

from prompt_programs.vocab import CONTEXTS_DIR, KINDS_DIR, ROOT, load
from prompt_programs.vocab_source import MANIFEST, PACK, SCHEMA, SOURCE, read_manifest, tree_sha, usable

DEFAULT_PACK_VOCAB = Path(__file__).resolve().parents[3] / "stimma-skills" / PACK / "vocab"


def _namespaces(root: Path) -> List[str]:
    return sorted(p.name for p in root.iterdir() if p.is_dir() and p.name not in (KINDS_DIR, CONTEXTS_DIR))


def check(root: Path) -> Dict[str, Any]:
    """The root's manifest after checking it: schema readable, tree_sha current, loads with no problem."""
    m = read_manifest(root)
    if m is None:
        raise SystemExit(f"{root}: no readable {MANIFEST}")
    if not isinstance(m.get("schema"), int) or m["schema"] > SCHEMA:
        raise SystemExit(f"{root}: schema {m.get('schema')!r}; this app reads {SCHEMA}")
    if not isinstance(m.get("release"), int) or m["release"] < 1:
        raise SystemExit(f"{root}: release must be a whole number of 1 or more")
    if m.get("tree_sha") != tree_sha(root):
        raise SystemExit(f"{root}: tree_sha is stale; run `stimma vocab release`")
    v = load((root,))
    usable(v)
    print(f"{root}: schema {m['schema']}, release {m['release']}, {len(v.leaves)} lists, {len(v.kinds)} kinds, "
          f"{len(v.tables)} tables ({v.version})")
    return m


def release(root: Path, force: bool = False) -> None:
    usable(load((root,)))   # raises on any problem: a release is a tree the app loads strictly
    m = read_manifest(root) or {"schema": SCHEMA, "release": 0}
    sha = tree_sha(root)
    if m.get("tree_sha") == sha and not force:
        print(f"{root}: unchanged since release {m.get('release')}")
        return
    m = {"schema": SCHEMA, "release": int(m.get("release") or 0) + 1, "tree_sha": sha, "namespaces": _namespaces(root)}
    (root / MANIFEST).write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")
    print(f"{root}: release {m['release']} ({sha[:12]})")


def _commit(root: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%H", "--", "."],
                             capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", "."],
                               capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""
    return out + ("+uncommitted" if dirty else "")


def sync(src: Path) -> None:
    """Replace the app's snapshot with the pack's vocab/: staged next to it, checked, then swapped in."""
    src, dest = src.resolve(), ROOT.resolve()
    if src == dest or dest in src.parents or src in dest.parents:
        raise SystemExit(f"{src}: that is (or holds) the app's own snapshot; point sync at stimma-essentials/vocab")
    m = check(src)
    stage = Path(tempfile.mkdtemp(prefix=".vocab-sync-", dir=dest.parent))
    old = dest.with_name(f".vocab-old-{stage.name[-8:]}")
    try:
        for p in sorted(src.rglob("*.json")):
            out = stage / p.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, out)
        if (dest / "LICENSE").is_file():
            shutil.copyfile(dest / "LICENSE", stage / "LICENSE")
        source = {"pack": PACK, "release": m["release"], "tree_sha": m["tree_sha"], "commit": _commit(src)}
        (stage / SOURCE).write_text(json.dumps(source, indent=2) + "\n", encoding="utf-8")
        if check(stage) != m:
            raise SystemExit(f"{src}: changed while syncing; run sync again")
        os.rename(dest, old)
        try:
            os.rename(stage, dest)
        except BaseException:
            os.rename(old, dest)
            raise
        shutil.rmtree(old)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
    print(f"synced {PACK} vocabulary release {m['release']} into the app's snapshot")


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(prog="stimma vocab")
    ap.add_argument("command", choices=("check", "release", "sync"))
    ap.add_argument("root", nargs="?", default=None)
    ap.add_argument("--force", action="store_true", help="release: bump even when nothing changed")
    a = ap.parse_args(argv)
    root = Path(a.root).expanduser().resolve() if a.root else DEFAULT_PACK_VOCAB
    if a.command == "check":
        check(root)
    elif a.command == "release":
        release(root, a.force)
    else:
        sync(root)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
