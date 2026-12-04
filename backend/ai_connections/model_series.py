"""Which plan models to show: the newest in each series, retired ones hidden.

Each plan gives its live model list at run time (Claude Code's ``initialize``
response, ``agy models``, ChatGPT's ``/v1/models``), so a new model needs no
new Stimma. None of those lists says which series a model belongs to, so a
small manifest does:

* ``models``: ``{id: {"series": ..., "version": "5.5"}}`` for ids that parsing
  would get wrong, or ``{id: {"hidden": true}}``;
* ``retired``: id patterns (``fnmatch``) never shown;
* ``include`` / ``exclude``: id patterns a plan's list is limited to;
* ``defaults``: per role (``agent``, ``fast``), series in order of preference;
* ``fallback``: a model list to show when a plan can't give its own.

The manifest comes from Stimma Cloud (``STIMMA_MODEL_SERIES_URL`` overrides the
address), is cached on disk, and a copy ships with Stimma. Ids the manifest
doesn't mention are parsed (``claude-opus-5-5`` is series ``opus``, version
5.5), so a manifest that lags behind still shows new models.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence, TypeVar

from core.logging import get_logger

log = get_logger(__name__)

SCHEMA = 1
BUNDLED_PATH = Path(__file__).with_name("model_series.json")
URL_ENV = "STIMMA_MODEL_SERIES_URL"
URL_PATH = "/api/models/series.json"
FRESH_SECONDS = 6 * 3600  # how long a fetched manifest is used before asking again
RETRY_SECONDS = 3600  # after a failed fetch, wait this long before trying again
FETCH_TIMEOUT = 5.0
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")

Version = tuple[int, ...]
T = TypeVar("T")


@dataclass(frozen=True)
class Series:
    series: str
    version: Version


# ---------------------------------------------------------------------------
# Parsing ids (used when the manifest doesn't name a model)
# ---------------------------------------------------------------------------


def parse_claude(model_id: str) -> Optional[Series]:
    """``opus`` 5.5 from ``claude-opus-5-5``; also ``claude-3-5-sonnet-20241022`` and aliases."""
    base = re.sub(r"\[.*?\]$", "", model_id.strip().lower())
    tokens = [t for t in re.split(r"[-_.]", base) if t]
    if tokens and tokens[0] == "claude":
        tokens = tokens[1:]
    series = next((t for t in tokens if t.isalpha()), None)
    if not series:
        return None
    return Series(series, tuple(int(t) for t in tokens if t.isdigit() and len(t) <= 3))


def parse_chatgpt(model_id: str) -> Optional[Series]:
    """``sol`` 6.2 from ``gpt-6.2-sol``. Other shapes (``gpt-6.2-sol-mini``) aren't plan models."""
    parts = model_id.strip().lower().split("-")
    if len(parts) != 3 or parts[0] != "gpt" or not parts[2].isalpha():
        return None
    pieces = parts[1].split(".")
    if not all(p.isdigit() for p in pieces):
        return None
    return Series(parts[2], tuple(int(p) for p in pieces))


def split_antigravity(model_id: str) -> tuple[str, Optional[str]]:
    """(``gemini-4-neon``, ``high``) from ``gemini-4-neon-high``: agy appends the effort."""
    tokens = model_id.lower().split("-")
    if len(tokens) > 1 and tokens[-1] in EFFORTS:
        return "-".join(tokens[:-1]), tokens[-1]
    return "-".join(tokens), None


def parse_antigravity(model_id: str) -> Optional[Series]:
    """``neon`` 4 from ``gemini-4-neon`` (with or without the effort suffix)."""
    base, _ = split_antigravity(model_id)
    tokens = base.split("-")
    words = [t for t in tokens if t.isalpha() and t != "gemini"]
    if not words:
        return None
    return Series(words[-1], tuple(int(t) for t in tokens if t.isdigit()))


# What each plan may ever show, whatever the series list says. Antigravity also
# lists other vendors' models; Stimma shows only its Gemini ones.
ONLY: dict[str, tuple[str, ...]] = {
    "antigravity": ("gemini-*",),
}

PARSERS: dict[str, Callable[[str], Optional[Series]]] = {
    "claude": parse_claude,
    "chatgpt": parse_chatgpt,
    "antigravity": parse_antigravity,
}


def parse_version(text: Any) -> Version:
    return tuple(int(p) for p in re.findall(r"\d+", str(text or "")))


# ---------------------------------------------------------------------------
# The manifest
# ---------------------------------------------------------------------------


def _valid(data: Any) -> bool:
    return (isinstance(data, dict) and data.get("schema") == SCHEMA
            and isinstance(data.get("plans"), dict))


def load_bundled() -> dict:
    try:
        data = json.loads(BUNDLED_PATH.read_text())
    except (OSError, ValueError):
        log.warning("the bundled model series list is unreadable")
        return {"schema": SCHEMA, "plans": {}}
    return data if _valid(data) else {"schema": SCHEMA, "plans": {}}


def cloud_base_url() -> str:
    """The Stimma Cloud address in use (environment, then settings, then the default)."""
    from cloud_runtime import effective_cloud_base_url

    try:
        from config import get_settings

        configured = get_settings().cloud.base_url
    except Exception:
        configured = None
    return effective_cloud_base_url(configured)


def manifest_url() -> Optional[str]:
    override = (os.environ.get(URL_ENV) or "").strip()
    if override:
        return None if override.lower() in ("off", "none", "0") else override
    return f"{cloud_base_url()}{URL_PATH}"


def _origin(url: str) -> Optional[tuple[str, str, int]]:
    import httpx

    try:
        parsed = httpx.URL(url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return None
    return parsed.scheme, parsed.host.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def _is_cloud(url: str) -> bool:
    """True only for Stimma Cloud's own origin: its access headers go nowhere else."""
    origin = _origin(url)
    return origin is not None and origin == _origin(cloud_base_url())


def cache_path() -> Path:
    from . import programs

    return programs.data_root() / "ai-connections-models.json"


class ManifestStore:
    """The manifest in use: fetched from Stimma Cloud, cached, or the copy Stimma ships with."""

    def __init__(self) -> None:
        self._data: Optional[dict] = None
        self._fetched_at: float = 0.0  # wall clock of the copy in use (0: bundled)
        self._next_try: float = 0.0
        self._lock = asyncio.Lock()

    def reset(self) -> None:
        self._data = None
        self._fetched_at = 0.0
        self._next_try = 0.0
        self._lock = asyncio.Lock()

    def current(self) -> dict:
        if self._data is None:
            # With fetching turned off, the copy Stimma ships with is the only one.
            cached = _read_cache().get("manifest") if manifest_url() else None
            if isinstance(cached, dict) and _valid(cached.get("data")):
                self._data = cached["data"]
                self._fetched_at = float(cached.get("fetched_at") or 0)
            else:
                self._data = load_bundled()
        return self._data

    def plan(self, kind: str) -> dict:
        plan = self.current()["plans"].get(kind)
        if isinstance(plan, dict):
            return plan
        bundled = load_bundled()["plans"].get(kind)
        return bundled if isinstance(bundled, dict) else {}

    def stale(self) -> bool:
        self.current()
        return time.time() - self._fetched_at >= FRESH_SECONDS

    def due(self) -> bool:
        """A fetch would happen now: the copy is old, no failure wait, and fetching is allowed."""
        return self.stale() and time.monotonic() >= self._next_try and bool(manifest_url()) and not _offline()

    async def refresh(self, *, force: bool = False) -> bool:
        """Fetch the manifest when the copy in use is old. Never raises; True when it changed."""
        if not force and (not self.stale() or time.monotonic() < self._next_try):
            return False
        url = manifest_url()
        if not url or _offline():
            return False
        async with self._lock:
            # Callers that queued behind a fetch see its result: a fresh copy or a backoff.
            if not force and (not self.stale() or time.monotonic() < self._next_try):
                return False
            try:
                data = await asyncio.wait_for(_fetch_json(url), FETCH_TIMEOUT)
            except Exception as exc:
                self._next_try = time.monotonic() + RETRY_SECONDS
                log.info("model series list unavailable; using the saved copy", reason=type(exc).__name__)
                return False
            if not _valid(data):
                self._next_try = time.monotonic() + RETRY_SECONDS
                log.warning("model series list from the cloud didn't look right; using the saved copy")
                return False
            changed = data != self._data
            self._data = data
            self._fetched_at = time.time()
            _update_cache({"manifest": {"fetched_at": self._fetched_at, "data": data}})
            return changed


store = ManifestStore()


def _offline() -> bool:
    try:
        from privacy_lockdown import is_privacy_lockdown_enabled

        return is_privacy_lockdown_enabled()
    except Exception:
        return False


async def _fetch_json(url: str) -> Any:
    """GET the manifest. Cloud access headers go only to Stimma Cloud's origin; redirects aren't followed."""
    import httpx
    from cloud_runtime import with_cloud_access_headers

    from . import programs

    headers = with_cloud_access_headers() if _is_cloud(url) else {}
    async with programs.http_client(FETCH_TIMEOUT) as client:
        resp = await client.get(url, headers=headers, follow_redirects=False)
        if resp.is_redirect:
            raise httpx.HTTPStatusError("the series list address redirects", request=resp.request, response=resp)
        resp.raise_for_status()
        return resp.json()


async def refresh(*, force: bool = False) -> bool:
    """Bring the manifest up to date if it's old; when it changed, bring the pickers up to date too."""
    changed = await store.refresh(force=force)
    if changed:
        try:
            from .picker import series_list_changed

            await series_list_changed()
        except Exception:
            log.warning("could not apply the new model series list to the pickers", exc_info=True)
    return changed


_background: Optional[asyncio.Task] = None


def refresh_soon() -> None:
    """``refresh()`` in the background when it's due; never waits on the network."""
    global _background
    if _background is not None and not _background.done():
        return
    if not store.due():
        return
    try:
        _background = asyncio.get_running_loop().create_task(refresh())
    except RuntimeError:
        return


# ---------------------------------------------------------------------------
# Saved state: the cached manifest and each plan's last live list
# ---------------------------------------------------------------------------


def _read_cache() -> dict:
    try:
        data = json.loads(cache_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _update_cache(patch: dict) -> None:
    from . import programs

    try:
        data = _read_cache()
        data.update(patch)
        path = cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        programs._atomic_write(path, json.dumps(data, indent=2))
    except OSError:
        log.warning("could not save the model list cache", exc_info=True)


def save_last_seen(kind: str, raw: list) -> None:
    """Remember a plan's live list, to show when the plan can't give one."""
    data = _read_cache()
    seen = data.get("last_seen") if isinstance(data.get("last_seen"), dict) else {}
    if seen.get(kind) == raw:
        return
    seen[kind] = raw
    _update_cache({"last_seen": seen})


def last_seen(kind: str) -> Optional[list]:
    seen = _read_cache().get("last_seen")
    raw = seen.get(kind) if isinstance(seen, dict) else None
    return raw if isinstance(raw, list) and raw else None


def fallback(kind: str) -> list[dict]:
    items = store.plan(kind).get("fallback")
    return [i for i in items if isinstance(i, dict) and i.get("id")] if isinstance(items, list) else []


# ---------------------------------------------------------------------------
# Classifying and reducing a live list
# ---------------------------------------------------------------------------


def _patterns(plan: dict, key: str) -> list[str]:
    value = plan.get(key)
    return [str(p).lower() for p in value if isinstance(p, str)] if isinstance(value, list) else []


def _matches(model_id: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(model_id, p) for p in patterns)


def _rule_id(kind: str, model_id: str) -> str:
    """The id the manifest's rules apply to: Antigravity's effort variants follow their base model."""
    mid = model_id.strip().lower()
    return split_antigravity(mid)[0] if kind == "antigravity" else mid


def _entry(plan: dict, mid: str) -> Optional[dict]:
    entries = plan.get("models") if isinstance(plan.get("models"), dict) else {}
    entry = entries.get(mid)
    return entry if isinstance(entry, dict) else None


def classify(kind: str, model_id: str) -> Optional[Series]:
    """The series and version of one id, or None when it isn't shown.

    What the plan may ever show (``ONLY``) and the plan's ``include`` list
    limit everything, explicit entries included; then hidden entries,
    ``exclude`` and ``retired``; then an entry's series, or the parsed id.
    """
    plan = store.plan(kind)
    mid = _rule_id(kind, model_id)
    if not mid:
        return None
    if kind in ONLY and not _matches(mid, ONLY[kind]):
        return None
    include = _patterns(plan, "include")
    if include and not _matches(mid, include):
        return None
    entry = _entry(plan, mid)
    if entry is not None and entry.get("hidden"):
        return None
    if _matches(mid, _patterns(plan, "exclude")) or _matches(mid, _patterns(plan, "retired")):
        return None
    parser = PARSERS.get(kind)
    parsed = parser(mid) if parser else None
    if entry is not None and entry.get("series"):
        version = parse_version(entry["version"]) if "version" in entry else (parsed.version if parsed else ())
        return Series(str(entry["series"]).lower(), version)
    return parsed


def series_of(kind: str, model_id: str) -> Optional[Series]:
    """A model's series and version even when it is retired, so choices of it can follow the newest."""
    mid = _rule_id(kind, model_id)
    entry = _entry(store.plan(kind), mid)
    parser = PARSERS.get(kind)
    parsed = parser(mid) if parser else None
    if entry is not None and entry.get("series"):
        version = parse_version(entry["version"]) if "version" in entry else (parsed.version if parsed else ())
        return Series(str(entry["series"]).lower(), version)
    return parsed


def newest(kind: str, items: Sequence[T], model_id: Callable[[T], str]) -> list[tuple[T, Series]]:
    """The newest item in each series, in the order each series first appears."""
    best: dict[str, tuple[T, Series]] = {}
    order: list[str] = []
    for item in items:
        found = classify(kind, model_id(item))
        if found is None:
            continue
        if found.series not in best:
            order.append(found.series)
            best[found.series] = (item, found)
        elif found.version > best[found.series][1].version:
            best[found.series] = (item, found)
    return [best[s] for s in order]


def defaults(kind: str) -> dict[str, list[str]]:
    raw = store.plan(kind).get("defaults")
    out: dict[str, list[str]] = {}
    if isinstance(raw, dict):
        for role in ("agent", "fast"):
            value = raw.get(role)
            if isinstance(value, str):
                value = [value]
            if isinstance(value, list):
                out[role] = [str(s).lower() for s in value if isinstance(s, str)]
    return out


def mark_defaults(kind: str, models: list) -> None:
    """Set ``default_for`` on the model each role prefers (first series present wins)."""
    for model in models:
        model.default_for = [r for r in model.default_for if r not in ("agent", "fast")]
    for role, order in defaults(kind).items():
        chosen = next((m for s in order for m in models if m.series == s), None)
        if chosen is not None:
            chosen.default_for.append(role)
