"""Run a production program in a fresh, limited subprocess and return its timeline document.

Every run starts ``worker.py`` with this Python, sends the request on stdin and reads one JSON
response from stdout. The worker runs the program with restricted builtins and ``math`` as the
only import, under CPU, memory, file-size and open-file limits on POSIX, with a stripped
environment in an empty temporary directory, and the whole process group is killed when the
wall-clock timeout passes.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any

WORKER_PATH = Path(__file__).resolve().with_name("worker.py")
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_STDERR_BYTES = 16 * 1024
WORKER_MEMORY_BYTES = 512 * 1024 * 1024


class ProductionProgramError(Exception):
    """The program could not produce a timeline. ``line`` is the line in the program file."""

    def __init__(self, message: str, *, line: int | None = None, error_type: str = "ProgramError"):
        super().__init__(message)
        self.message = message
        self.line = line
        self.error_type = error_type

    def to_dict(self) -> dict:
        return {"error": self.message, "line": self.line, "error_type": self.error_type}


def _worker_env(work_dir: str, cpu_limit: int) -> dict[str, str]:
    env = {
        "HOME": work_dir,
        "TMPDIR": work_dir,
        "TEMP": work_dir,
        "TMP": work_dir,
        "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "STIMMA_PRODUCTION_CPU_LIMIT": str(cpu_limit),
        "STIMMA_PRODUCTION_MEMORY_LIMIT_BYTES": str(WORKER_MEMORY_BYTES),
    }
    for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _kill(proc: asyncio.subprocess.Process) -> None:
    if os.name == "posix" and proc.pid:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def run_program(*, program_source: str, filename: str = "video.py", slots: dict,
                      edits: dict | None = None, timeout: float = 5.0, rules: int | None = None) -> dict:
    """Run the program and return the timeline document. Text items carry no "image" yet."""
    request = {"program_source": program_source, "filename": filename or "video.py", "slots": slots or {},
               "edits": edits or {}, "rules": rules}
    payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
    work_dir = tempfile.mkdtemp(prefix="stimma-production-")
    cpu_limit = max(2, int(math.ceil(timeout)) + 1)
    kwargs: dict[str, Any] = {
        "cwd": work_dir,
        "env": _worker_env(work_dir, cpu_limit),
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    try:
        try:
            # -I: no user site, no environment, no script directory on sys.path; -S: skip site.
            proc = await asyncio.create_subprocess_exec(sys.executable, "-I", "-S", str(WORKER_PATH), **kwargs)
        except OSError as e:
            raise ProductionProgramError(f"could not start the program runner: {e}", error_type="WorkerError") from e
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout=timeout)
        except asyncio.TimeoutError:
            _kill(proc)
            await proc.wait()
            raise ProductionProgramError(
                f"the program ran longer than {timeout:g}s and was stopped; look for a loop that never ends",
                error_type="TimeoutError") from None
        except BaseException:
            _kill(proc)
            try:
                await proc.wait()
            except Exception:
                pass
            raise
        finally:
            _kill(proc)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    if len(stdout) > MAX_RESPONSE_BYTES:
        raise ProductionProgramError("the program produced a timeline that is too large", error_type="ProgramError")
    if not stdout:
        tail = (stderr or b"")[-MAX_STDERR_BYTES:].decode("utf-8", "replace").strip()
        rc = proc.returncode
        if rc is not None and rc < 0:
            sig = -rc
            reason = {getattr(signal, "SIGXCPU", -1): "it used too much CPU time",
                      signal.SIGKILL: "it was killed (too much CPU time or memory)"}.get(sig, f"signal {sig}")
            raise ProductionProgramError(f"the program was stopped: {reason}", error_type="LimitError")
        raise ProductionProgramError(f"the program runner exited without a result (exit {rc}): {tail[-500:]}",
                                     error_type="WorkerError")
    try:
        response = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ProductionProgramError(f"the program runner returned unreadable output: {e}",
                                     error_type="WorkerError") from e
    if not response.get("ok"):
        raise ProductionProgramError(str(response.get("message") or "the program failed"),
                                     line=response.get("line"),
                                     error_type=str(response.get("error_type") or "ProgramError"))
    return response["timeline"]


# ---- hand edits ----------------------------------------------------------------------------

def _merge_flat(saved: dict | None, draft: dict | None) -> dict:
    out = dict(saved or {})
    for k, v in (draft or {}).items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def valid_order(order: Any) -> bool:
    """A hand order of the main track: a list of item ids."""
    return isinstance(order, list) and all(isinstance(i, str) for i in order)


def merge_edits(saved: dict | None, draft: dict | None) -> dict:
    """Effective edits: the draft merged over the saved edits.

    Overrides merge per item id and key; takes and params merge per key. A draft value of None
    removes that key (an item id set to None removes all of that item's overrides). A draft
    ``order`` replaces the saved one whole; a draft ``order`` of None removes it.
    """
    saved = saved or {}
    draft = draft or {}
    overrides: dict = {k: dict(v) for k, v in (saved.get("overrides") or {}).items() if isinstance(v, dict)}
    for item_id, ov in (draft.get("overrides") or {}).items():
        if ov is None:
            overrides.pop(item_id, None)
            continue
        if not isinstance(ov, dict):
            continue
        merged = _merge_flat(overrides.get(item_id), ov)
        if merged:
            overrides[item_id] = merged
        else:
            overrides.pop(item_id, None)
    out = {
        "overrides": overrides,
        "takes": _merge_flat(saved.get("takes"), draft.get("takes")),
        "params": _merge_flat(saved.get("params"), draft.get("params")),
    }
    for key in ("added", "clips"):
        merged = _merge_flat(saved.get(key), draft.get(key))
        if merged:
            out[key] = merged
    order = draft["order"] if "order" in draft else saved.get("order")
    if valid_order(order):
        out["order"] = list(order)
    return out


# ---- summary for the agent -----------------------------------------------------------------

def _s(v: float | None) -> float | None:
    return None if v is None else round(float(v), 2)


def _template_name(name: str | None) -> str:
    try:
        from productions.templates import NAMES
    except ImportError:  # imported as a top-level module in some tools
        from templates import NAMES  # type: ignore
    return (NAMES.get(name or "") or "template").lower()


def summarize_timeline(timeline: dict) -> dict:
    """A compact view of a timeline for the agent to read."""
    slots = timeline.get("slots") or {}
    take_labels = {(name, t.get("id")): t.get("label") for name, s in slots.items() for t in s.get("takes") or []}
    items = []
    for track in timeline.get("tracks") or []:
        for it in track.get("items") or []:
            row: dict[str, Any] = {"id": it["id"], "track": track["id"], "kind": it.get("kind"),
                                   "start": _s(it.get("start")), "length": _s(it.get("duration")),
                                   "line": it.get("line")}
            if it.get("slot"):
                row["slot"] = it["slot"]
                row["take"] = it.get("take")
                label = take_labels.get((it["slot"], it.get("take")))
                if label:
                    row["take_label"] = label
            if it.get("kind") in ("clip", "audio"):
                row["src"] = [_s(it.get("src_in")), _s(it.get("src_out"))]
            if it.get("hold") and it.get("kind") == "clip":
                row["hold"] = True
            elif it.get("kind") == "clip" and track["id"] == "V1" and abs(float(it.get("speed") or 1.0) - 1.0) > 1e-3:
                row["speed"] = round(float(it["speed"]), 3)
            if it.get("freeze"):
                row["freeze"] = _s(it["freeze"])
            if it.get("kind") == "text":
                row["text"] = it.get("text")
            if it.get("kind") == "graphic":
                el = it.get("element") or {}
                row["graphic"] = el.get("type")
                words = el.get("name") or (" ".join(el.get("words") or [])[:60] if el.get("words") else None)
                if words:
                    row["text"] = words
            if it.get("look"):
                row["look"] = it["look"]
            m = it.get("motion") or {}
            moves = [m[s]["kind"] for s in ("enter", "exit") if m.get(s)]
            if moves:
                row["moves"] = moves
            tr = it.get("transition")
            if tr and tr.get("kind") not in (None, "cut"):
                row["transition"] = f"{tr['kind']} {round(float(tr.get('duration') or 0), 2):g}s"
                if tr.get("asked"):
                    row["transition"] += f" (shortened from {round(float(tr['asked']), 2):g}s to fit)"
            if it.get("label") and it["label"] != it["id"]:
                row["label"] = it["label"]
            if it.get("edited"):
                row["edited"] = list(it["edited"])
            if it.get("added"):
                row["added"] = True
            items.append(row)
    items.sort(key=lambda r: (r["start"] or 0.0, ["V1", "V2", "text", "audio"].index(r["track"])
                              if r["track"] in ("V1", "V2", "text", "audio") else 9))
    knobs = [{k: p.get(k) for k in ("name", "kind", "label", "value", "default", "min", "max", "options")
              if p.get(k) is not None} for p in timeline.get("params") or []]
    for k in knobs:
        if "options" in k:
            k["options"] = [o.get("value") for o in k["options"]]
    out = {
        "duration": _s(timeline.get("duration")),
        "size": [timeline.get("width"), timeline.get("height")],
        "fps": timeline.get("fps"),
        "items": items,
        "knobs": knobs,
        "slots": {name: {"chosen": s.get("chosen"), "takes": len(s.get("takes") or []), "used": s.get("used", True)}
                  for name, s in slots.items()},
        "orphans": list(timeline.get("orphans") or []),
        "warnings": list(timeline.get("warnings") or []),
    }
    if timeline.get("music_loops"):
        out["music_loops"] = timeline["music_loops"]
    out_removed = [r for r in timeline.get("removed") or [] if isinstance(r, dict)]
    # A template whose parts were all removed is named once, as a whole.
    shown = {(it.get("template") or {}).get("id") for track in timeline.get("tracks") or []
             for it in track.get("items") or []} - {None}
    removed, named = [], set()
    for r in out_removed:
        t = r.get("template") or {}
        if t.get("id") and t["id"] not in shown:
            if t["id"] not in named:
                named.add(t["id"])
                removed.append(f"{t['id']} (the whole {_template_name(t.get('name'))}, every part)")
        else:
            removed.append(r.get("id"))
    if removed:
        out["removed"] = removed
    made = timeline.get("shape")
    if made and list(made) != out["size"]:
        out["made_size"] = list(made)
    order = timeline.get("order") or {}
    if order.get("hand"):
        out["hand_order"] = [it["id"] for track in timeline.get("tracks") or [] if track.get("id") == "V1"
                             for it in track.get("items") or []]
    if timeline.get("log"):
        out["log"] = list(timeline["log"])[:50]
    return out
