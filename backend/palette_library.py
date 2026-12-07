"""Color palettes shipped by installed stimpacks (``<pack>/palettes/*.json``).

File format::

    {"name": "Collection name",
     "palettes": [{"name": "optional", "colors": ["#rrggbb", ...], "color_names": ["optional", ...]}]}

Each palette gets an ``id`` of ``<pack>/<file stem>/<name or index>``; one
without a name is called ``No. <index + 1>``. Files are parsed once per
modification time. A malformed file or entry is skipped with a log line.
"""

from __future__ import annotations

import json
import random
import threading
from pathlib import Path
from typing import Any, Optional

from core.logging import get_logger
from scalable_image_bundle import normalize_hex_color

log = get_logger(__name__)

_cache: dict[Path, tuple[tuple[int, int], list[dict[str, Any]]]] = {}
_cache_lock = threading.Lock()


def _parse_palette_file(pack: str, path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        log.warning(f"Skipping palette file {pack}/{path.name}: {type(exc).__name__}: {exc}")
        return []
    entries = data.get("palettes") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        log.warning(f"Skipping palette file {pack}/{path.name}: no 'palettes' list")
        return []

    out: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    skipped = 0
    for index, entry in enumerate(entries):
        colors = entry.get("colors") if isinstance(entry, dict) else None
        hexes = [normalize_hex_color(c) for c in colors] if isinstance(colors, list) else []
        if not hexes or any(h is None or not isinstance(c, str) for h, c in zip(hexes, colors)):
            skipped += 1
            continue
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        key = name if name and name not in used_ids else str(index)
        used_ids.add(key)
        palette: dict[str, Any] = {
            "id": f"{pack}/{path.stem}/{key}",
            "name": name or f"No. {index + 1}",
            "colors": hexes,
        }
        names = entry.get("color_names")
        if isinstance(names, list) and len(names) == len(hexes) and all(isinstance(n, str) for n in names):
            palette["color_names"] = names
        out.append(palette)
    if skipped:
        log.warning(f"Skipped {skipped} malformed palette(s) in {pack}/{path.name}")
    return out


def _load_file(pack: str, path: Path) -> list[dict[str, Any]]:
    try:
        st = path.stat()
    except OSError:
        return []
    stamp = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    palettes = _parse_palette_file(pack, path)
    with _cache_lock:
        _cache[path] = (stamp, palettes)
    return palettes


def library_palettes(colors: Optional[int] = None, profile_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Every installed palette, or only those with exactly ``colors`` colors."""
    from agent.v2 import stimpacks

    found: list[dict[str, Any]] = []
    for pack, path in stimpacks.list_stimpack_palette_files(profile_id=profile_id):
        for palette in _load_file(pack, path):
            if colors is None or len(palette["colors"]) == colors:
                found.append(dict(palette))
    return found


def random_palettes(colors: int, count: int, profile_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Up to ``count`` palettes of ``colors`` colors, drawn at random from the library."""
    pool = library_palettes(colors=colors, profile_id=profile_id)
    picks = random.sample(pool, min(count, len(pool)))
    return [{k: v for k, v in p.items() if k != "id"} for p in picks]
