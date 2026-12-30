"""``stimma.video``: the agent builds a video from clips with a small program.

``check`` runs the program and reports the timeline; ``save`` also renders it
and saves the mp4 with its program and takes; ``fetch`` brings a saved video's
program back into the workspace. The result of ``save`` is shown like any
other result: ``stimma.show(r, role="final", artifact=True)`` the first time,
``revises=<asset id>`` after that.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.profile_context import get_current_profile
from database import MediaItem

from agent.v2.code_runtime import MediaRecord, ToolResult
from productions import bundle as B
from productions.beats import find_beats

_TIMEOUT_CHECK = 5.0


class VideoProgramError(Exception):
    """The video program failed; the message names the program line."""

    def __init__(self, message: str, *, line: int | None = None, filename: str = "video.py"):
        self.line = line
        self.filename = filename
        where = f"{filename} line {line}: " if line else f"{filename}: "
        super().__init__(where + message)


@dataclass(repr=False)
class VideoResult(ToolResult):
    """A saved video: a ``ToolResult`` plus its timeline summary and leftover hand edits."""

    duration: float | None = None
    fps: float | None = None
    summary: dict[str, Any] = field(default_factory=dict)
    orphans: list[dict[str, Any]] = field(default_factory=list)
    base_asset_id: int | None = None
    program: str | None = None
    title: str | None = None

    def text(self) -> str:
        size = f"{self.width}x{self.height}" if self.width and self.height else "unknown size"
        length = f"{self.duration:.2f} s" if isinstance(self.duration, (int, float)) else "unknown length"
        rate = f" at {self.fps:g} fps" if isinstance(self.fps, (int, float)) else ""
        lines = [f"Video saved: media_id={self.media_id}, {length}, {size}{rate}, file {Path(self.path).as_posix()!r}."]
        lines.extend(format_summary(self.summary))
        lines.extend(format_orphans(self.orphans))
        if self.base_asset_id is not None:
            lines.append(
                f'Show it as the next version: stimma.show(r, role="final", revises={self.base_asset_id}, '
                'revision_note="what changed").'
            )
        else:
            named = f", title={self.title!r}" if self.title else ""
            lines.append(f'Show it: stimma.show(r, role="final", artifact=True{named}).')
        return "\n".join(lines)

    def __repr__(self) -> str:
        return self.text()

    __str__ = __repr__


# ---------------------------------------------------------------------------
# Plain-text forms the agent reads
# ---------------------------------------------------------------------------


def _num(value: Any) -> str:
    return f"{value:.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)


def format_summary(summary: dict[str, Any]) -> list[str]:
    """A timeline summary as short lines the agent reads."""
    if not isinstance(summary, dict) or not summary:
        return []
    lines: list[str] = []
    size = summary.get("size")
    head = [f"length {_num(summary.get('duration'))} s"] if summary.get("duration") is not None else []
    if isinstance(size, (list, tuple)) and len(size) == 2 and all(size):
        head.append(f"{size[0]}x{size[1]}")
    if summary.get("fps"):
        head.append(f"{summary['fps']:g} fps" if isinstance(summary["fps"], (int, float)) else f"{summary['fps']} fps")
    if head:
        lines.append("Timeline: " + ", ".join(head))
    middle_passes = set()
    for loop in summary.get("music_loops") or []:
        lines.append(f"Music {loop['id']} repeats every {loop['beats']} beats "
                     f"({loop['period']:g} s) with a {loop['crossfade']:g} s crossfade, {loop['passes']} passes.")
        # Keep the first and last pass and any hand edits in the printed
        # report. All passes remain available in the structured summary.
        middle_passes.update(f"{loop['id']}~{n}" for n in range(2, loop["passes"]))
    if summary.get("made_size"):
        w, h = summary["made_size"]
        lines.append(f"The person gave the video this shape by hand. The program goes on working in {w}x{h}; what it places "
                     "is fitted to the new shape by itself, so leave its size as it is.")
    for item in summary.get("items") or []:
        if not isinstance(item, dict):
            continue
        if item.get("id") in middle_passes and not (item.get("edited") or item.get("added")):
            continue
        start = item.get("start")
        length = item.get("length", item.get("duration"))
        where = " ".join(dict.fromkeys(str(x) for x in (item.get("track"), item.get("kind")) if x))
        text = f"  {item.get('id')} [{where}]"
        text += f" at {_num(start)} s for {_num(length)} s"
        extras = []
        if item.get("slot"):
            label = item.get("take_label")
            take = f"take {item.get('take')}" + (f" '{label}'" if label and not re.fullmatch(r"Take \d+", label) else "")
            extras.append(f"slot {item['slot']}, {take}")
        if item.get("src"):
            extras.append(f"source {_num(item['src'][0])}-{_num(item['src'][1])} s")
        if item.get("hold"):
            extras.append("held frame")
        if item.get("speed"):
            extras.append(f"plays at {item['speed']:g}x speed")
        if item.get("freeze"):
            extras.append(f"last frame held {_num(item['freeze'])} s")
        if item.get("transition"):
            extras.append(f"{item['transition']} in")
        if item.get("graphic"):
            extras.append(item["graphic"].replace("_", " "))
        if item.get("text"):
            extras.append(repr(item["text"]))
        if item.get("look"):
            extras.append(f"look {item['look']}")
        if item.get("moves"):
            extras.append("comes in and goes out: " + " / ".join(item["moves"]) if len(item["moves"]) > 1 else f"moves: {item['moves'][0]}")
        if item.get("lines", 1) > 1:
            extras.append(f"{item['lines']} lines")
        if item.get("sound"):
            extras.append(item["sound"])
        if item.get("added"):
            extras.append("added by hand")
        if item.get("edited"):
            extras.append("changed by hand: " + ", ".join(map(str, item["edited"])))
        if item.get("line"):
            extras.append(f"line {item['line']}")
        if extras:
            text += " (" + "; ".join(extras) + ")"
        lines.append(text)
    knobs = summary.get("knobs") or summary.get("params")
    if isinstance(knobs, list) and knobs:
        lines.append("Knobs: " + ", ".join(
            f"{k.get('name')}={k.get('value')!r}" for k in knobs if isinstance(k, dict)
        ))
    slots = summary.get("slots")
    if isinstance(slots, dict) and slots:
        parts = []
        for name, info in slots.items():
            info = info if isinstance(info, dict) else {}
            part = f"{name}: {info.get('chosen') or '-'} of {info.get('takes', 0)} take(s)"
            if info.get("used") is False:
                part += ", not used"
            parts.append(part)
        lines.append("Slots: " + "; ".join(parts))
    for name, ids in (summary.get("not_playing") or {}).items():
        lines.append(
            f"The new take {', '.join(ids)} of slot '{name}' is there to switch to, but the video plays "
            f"{(slots.get(name) or {}).get('chosen') or 'another'}. If it is the change the person asked for, save again with "
            f"choose={{{name!r}: {ids[-1]!r}}}; if it is an option for them, say so."
        )
    removed = summary.get("removed")
    if removed:
        lines.append(
            f"Removed by hand: {', '.join(map(str, removed))}. The person took these out; keep them in the "
            "program and do not put them back unless they ask."
        )
    if any(isinstance(i, dict) and i.get("added") for i in summary.get("items") or []):
        lines.append(
            "Items marked 'added by hand' are the person's own. They keep their place by themselves: leave them "
            "out of the program, and do not reuse their ids."
        )
    hand_order = summary.get("hand_order")
    if hand_order:
        lines.append(
            f"Shot order set by hand: {', '.join(map(str, hand_order))}. Keep it; do not reorder the shots "
            "in the program unless they ask."
        )
    if summary.get("levels"):
        lines.append(summary["levels"])
    if summary.get("sound"):
        lines.append(summary["sound"])
    for warning in summary.get("warnings") or []:
        lines.append(f"Warning: {warning}")
    for entry in summary.get("log") or []:
        lines.append(f"Printed: {entry}")
    if not lines:
        lines.append(json.dumps(summary, ensure_ascii=False, default=str))
    return lines


def describe_sound(facts: dict[str, Any] | None, *, gain: float = 0.0) -> str:
    """How a sound is heard, in a few words; "" when it was not measured."""
    if not facts:
        return ""
    if facts.get("lufs") is None:
        return "no audible sound"
    return f"sound {round(facts['lufs'] + gain):d} LUFS"


def add_sound(summary: dict[str, Any], timeline: dict[str, Any], measured: dict[int, dict[str, Any] | None]) -> None:
    """Put each item's level, and when a sound is heard on the timeline, into a summary."""
    items = {it.get("id"): it for track in timeline.get("tracks") or [] for it in track.get("items") or []}
    shots: list[tuple[str, float]] = []
    for row in summary.get("items") or []:
        it = items.get(row.get("id")) or {}
        facts = measured.get(it.get("media_id"))
        if not facts:
            continue
        gain = float((it.get("gain_db") if it.get("kind") == "audio" else it.get("volume_db")) or 0.0)
        said = describe_sound(facts, gain=gain)
        if it.get("kind") == "audio" and facts.get("lufs") is not None:
            start, src, length = (float(it.get(k) or 0.0) for k in ("start", "src_in", "duration"))
            first, last = max(0.0, facts["from"] - src), min(length, facts["to"] - src)
            if last > first and (first > 0.05 or last < length - 0.05):
                said += f", heard {_num(start + first)}-{_num(start + last)} s"
            # A spoken line is labeled with its words: how fast they go tells whether it says them all.
            words = len(str(it.get("label") or "").split())
            if words >= 4 and 0 < last - first < 30:
                said += f", {words} words in {last - first:.1f} s"
            rest = facts["to"] - src - length
            if rest > 0.15 and float(it.get("media_duration") or 0.0) < 20:
                said += f", cut off: it goes on for {rest:.1f} s more"
        elif row.get("track") == "V1" and facts.get("lufs") is not None:
            shots.append((str(row.get("id")), facts["lufs"] + gain))
        row["sound"] = said
    if len(shots) > 1:
        quiet, loud = min(shots, key=lambda x: x[1]), max(shots, key=lambda x: x[1])
        if loud[1] - quiet[1] > 12:
            summary["levels"] = (
                f"The shots' own sound jumps in level: {quiet[0]} at {quiet[1]:.0f} LUFS, {loud[0]} at {loud[1]:.0f}. "
                "Bring them closer with volume_db, unless it is meant."
            )


def add_lines(summary: dict[str, Any], timeline: dict[str, Any]) -> None:
    """Put into a summary on how many lines each text comes out."""
    from productions import frames, graphics

    items = {i["id"]: i for t in timeline.get("tracks") or [] for i in t.get("items") or [] if i.get("kind") == "text"}
    for row in summary.get("items") or []:
        item = items.get(row.get("id"))
        if item:
            spec = frames.text_spec(item)
            lay = graphics.layout(frames._graphics_spec(spec), int(timeline["width"]), int(timeline["height"]))
            row["lines"] = max(1, len(lay["lines"]))


class VideoCheck(MediaRecord):
    """What ``check`` returns: the timeline summary as a dict that prints as plain lines."""

    def __repr__(self) -> str:
        return "\n".join(format_summary(dict(self)) + format_orphans(self.get("orphans"))) or "Empty timeline."

    __str__ = __repr__


def format_orphans(orphans: list[dict[str, Any]] | None) -> list[str]:
    if not orphans:
        return []
    names = ", ".join(
        f"{o.get('id')} ({', '.join(map(str, o.get('keys') or []))})" for o in orphans if isinstance(o, dict)
    )
    return [
        "Hand edits that no longer match anything in the program (an item id changed or was removed): "
        f"{names}. Keep the old id to keep the edit, or tell the person it was dropped."
    ]


# ---------------------------------------------------------------------------
# Workspace helpers
# ---------------------------------------------------------------------------


def _slug(text: str, fallback: str = "video") -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text or "")).strip("._-")[:60] or fallback


def _workspace_root(sdk) -> Path:
    return Path(sdk.workspace_dir).resolve()


def _frames_sheet(strip: Path, times: list[float]) -> bytes:
    """The frames of a strip in rows, each with its time above it."""
    import io

    from PIL import Image, ImageDraw

    with Image.open(strip) as img:
        frames = img.convert("RGB")
    w, h = frames.width // len(times), frames.height
    columns = 1 if len(times) == 1 else (2 if len(times) in (2, 4) else min(len(times), 3 if w >= h else 4))
    rows = -(-len(times) // columns)
    bar = 22
    sheet = Image.new("RGB", (columns * (w + 6) - 6, rows * (h + bar + 6) - 6), "#1a1a1a")
    draw = ImageDraw.Draw(sheet)
    for i, t in enumerate(times):
        x, y = (i % columns) * (w + 6), (i // columns) * (h + bar + 6)
        draw.text((x + 6, y + 4), f"{t:.2f} s", fill="#ffffff", font_size=14)
        sheet.paste(frames.crop((i * w, 0, (i + 1) * w, h)), (x, y + bar))
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=88)
    return out.getvalue()


def _row_height(facts: dict[str, Any], frames: int) -> int:
    """How tall a row of frames can be to be as wide as a picture the agent sees whole."""
    shape = (facts.get("width") or 16) / (facts.get("height") or 9)
    return int(min(260, max(80, LOOK_SIDE / frames / shape)))


LOOK_SIDE = 1024  # a picture larger than this is scaled down before the agent sees it


def _still_sheets(stills: list[tuple[str, Path]]) -> list[bytes]:
    """Keep IDs legible in view_image and decode just one full-size still at a time."""
    import io

    from PIL import Image, ImageDraw
    from utils.image_ops import open_oriented

    pages = []
    for start in range(0, len(stills), 16):
        page = stills[start:start + 16]
        cols = 2 if len(page) <= 4 else 3 if len(page) <= 9 else 4
        side = LOOK_SIDE // cols
        sheet = Image.new("RGB", (min(cols, len(page)) * side, -(-len(page) // cols) * side), "#1a1a1a")
        draw = ImageDraw.Draw(sheet)
        for i, (name, path) in enumerate(page):
            x, y = (i % cols) * side, (i // cols) * side
            title = " ".join(name.split())[:48]
            while title and draw.textlength(title, font_size=15) > side - 10:
                title = title[:-1]
            draw.text((x + 5, y + 3), title, fill="#ffffff", font_size=15)
            try:
                with open_oriented(path) as src:
                    src.thumbnail((side - 8, side - 26), Image.LANCZOS)
                    tile = src.convert("RGBA")
                sheet.paste(tile, (x + (side - tile.width) // 2, y + (side + 20 - tile.height) // 2), tile)
            except OSError:
                draw.text((x + 5, y + 30), "Preview unavailable", fill="#ffffff", font_size=14)
        out = io.BytesIO()
        sheet.save(out, "JPEG", quality=88)
        pages.append(out.getvalue())
    return pages


def _look_sheets(rows: list[tuple[str, Path, list[float]]]) -> list[bytes]:
    """A row of frames for each clip, named, each frame with its time: as many pictures as it takes to see them well."""
    import io

    from PIL import Image, ImageDraw

    bar, gap = 20, 6
    drawn = []
    for name, path, times in rows:
        with Image.open(path) as img:
            strip = img.convert("RGB")
        if strip.width > LOOK_SIDE:
            strip = strip.resize((LOOK_SIDE, max(1, round(strip.height * LOOK_SIDE / strip.width))), Image.LANCZOS)
        drawn.append((name, strip, times))
    pages: list[list] = [[]]
    used = 0
    for row in drawn:
        height = row[1].height + bar + gap
        if pages[-1] and used + height > LOOK_SIDE:
            pages.append([])
            used = 0
        pages[-1].append(row)
        used += height
    out = []
    for page in pages:
        sheet = Image.new("RGB", (max(img.width for _, img, _ in page), sum(img.height + bar + gap for _, img, _ in page)), "#1a1a1a")
        draw = ImageDraw.Draw(sheet)
        y = 0
        for name, img, times in page:
            w = img.width / len(times)
            for n, t in enumerate(times):
                draw.text((n * w + 4, y + 3), f"{name}  {t:.1f} s" if n == 0 else f"{t:.1f} s", fill="#ffffff", font_size=13)
            sheet.paste(img, (0, y + bar))
            y += img.height + bar + gap
        data = io.BytesIO()
        sheet.save(data, "JPEG", quality=88)
        out.append(data.getvalue())
    return out


def _rel(sdk, path: Path) -> str:
    try:
        return path.resolve().relative_to(_workspace_root(sdk)).as_posix()
    except ValueError:
        return path.name


def _read_program(sdk, file: str | os.PathLike[str]) -> tuple[str, str]:
    """``(source, display name)`` of a workspace program file."""
    from agent.v2.draw_sdk import _resolve_read_path

    raw = os.fspath(file) if isinstance(file, (str, os.PathLike)) else None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Pass the workspace path of the program file, e.g. stimma.video.check('video.py').")
    if "\n" in raw or "@production" in raw or "def " in raw:
        raise ValueError(
            "Pass a workspace .py file path (e.g. 'video.py'), not the program itself. "
            "Write the program with write_file first."
        )
    path = _resolve_read_path(sdk, raw.strip())
    if not path.is_file():
        raise FileNotFoundError(f"Program file not found: {raw.strip()}")
    if path.suffix.lower() != ".py":
        raise ValueError(f"The program must be a .py file, got '{path.name}'")
    return path.read_text(encoding="utf-8"), _rel(sdk, path)


def _reserve(sdk, root_fd, stem: str, suffix: str) -> Path:
    """Create an empty, new workspace file ``<stem><suffix>`` (or a unique variant); return its relative path."""
    from scalable_image_worker import open_confined_write_fd

    safe = _slug(stem)
    for rel in [Path(f"{safe}{suffix}")] + [Path(f"{safe}_{uuid.uuid4().hex[:8]}{suffix}") for _ in range(32)]:
        try:
            fd = open_confined_write_fd(None, rel, mode=0o600, root_fd=root_fd, exclusive=True)
        except FileExistsError:
            continue
        os.close(fd)
        return rel
    raise RuntimeError(f"Could not find a free workspace name for '{safe}{suffix}'")


# What a video keeps of another it is made after: how things look and sound, not when they happen.
LOOK_KEYS = {"look", "style", "color", "font", "size", "position", "fade", "gain_db", "volume_db", "mute", "duck", "adjust", "fade_in",
             "fade_out", "transition"}

PART_TOOLS = (
    ("Clips from words", "text-to-video"), ("Clips from a picture", "image-to-video"), ("Clips made longer", "video-extend"),
    ("Voices", "text-to-speech"), ("Music and sound effects (use these for music too: describe an instrumental)", "text-to-audio"), ("Pictures", "text-to-image"),
)
_TOLD = ("prompt", "duration", "extend_seconds", "width", "height", "megapixels", "generate_audio", "speaker")


def _reach(tool_id: str | None, name: str) -> str:
    """The range a tool takes for a parameter, " (2 to 20)", or "" when it does not say."""
    if not tool_id:
        return ""
    try:
        from providers.registry import ProviderRegistry

        found = ProviderRegistry().get_tool(tool_id)
        spec = ((found[1].parameter_schema or {}).get("properties") or {}).get(name) if found else None
    except Exception:
        return ""
    spec = spec if isinstance(spec, dict) else {}
    if spec.get("enum"):
        return f" (one of {', '.join(str(v) for v in spec['enum'][:12])})"
    low, high = spec.get("minimum"), spec.get("maximum")
    return f" ({low:g} to {high:g})" if isinstance(low, (int, float)) and isinstance(high, (int, float)) else ""


def part_tools(folder: Path) -> str:
    """The person's tools for the parts of a video, each with its arguments, read from the workspace's tool files."""
    import ast

    try:
        known = json.loads((folder.parent / ".manifest.json").read_text(encoding="utf-8")).get("tools") or {}
    except (OSError, ValueError):
        known = {}
    lines: list[str] = []
    for title, task in PART_TOOLS:
        rows = []
        for path in sorted((folder / task).glob("*.py"))[:12]:
            try:
                made = next(n for n in ast.parse(path.read_text(encoding="utf-8")).body if isinstance(n, ast.AsyncFunctionDef))
                tool_id = ((known.get(task.replace("-", "_")) or {}).get(made.name) or {}).get("tool_id")
                args = [a.arg if d is None else
                        f"{a.arg}={ast.unparse(d)}{_reach(tool_id, a.arg) if a.arg in ('duration', 'extend_seconds') else ''}"
                        for a, d in zip(made.args.kwonlyargs, made.args.kw_defaults)
                        if a.arg in _TOLD or a.arg.startswith("input_")]
                about = [line.strip() for line in (ast.get_docstring(made) or "").splitlines() if line.strip()]
            except (OSError, SyntaxError, StopIteration, ValueError):
                continue
            if task == "text-to-image":  # many, and alike
                rows.append(made.name)
                continue
            said = f": {about[1].split('. ')[0][:100]}" if len(about) > 1 else ""
            rows.append(f"  {made.name}({', '.join(args)}){said}")
        if rows:
            head = f"{title}: from stimma.tools.{task.replace('-', '_')} import"
            lines += [f"{head} {', '.join(rows)}"] if task == "text-to-image" else [f"{head} ...", *rows]
    if not lines:
        return ""
    return "\n".join(["Tools you have for the parts (a tool's file in .stimma/tools says more about its arguments)", *lines])


# ---------------------------------------------------------------------------
# The namespace
# ---------------------------------------------------------------------------


class StimmaVideoAPI:
    """``stimma.video`` — check, save and fetch videos built from clips with a program."""

    def __init__(self, sdk) -> None:
        self._sdk = sdk
        self._db_lock = asyncio.Lock()

    # -- help ---------------------------------------------------------------

    def help(self, topic: str | None = None) -> str:
        """How to build a video from clips with a program, and the tools to make its parts with (sync)."""
        from productions.help import video_help

        key = str(topic or "").strip().lower().removeprefix("stimma.video.")
        if key not in ("tools", "all", "everything"):
            return video_help(topic)
        tools = part_tools(Path(self._sdk.workspace_dir) / ".stimma" / "tools")
        if key == "tools":
            return tools or "No video, voice or music tools were found in this workspace."
        return "\n\n".join(part for part in (video_help("all"), tools) if part)

    async def frames(self, video: Any, *, count: int = 6, times: list[float] | None = None) -> str:
        """Frames of a clip or video in one picture, each with its time; returns its workspace path for view_image."""
        from productions import probe, render

        if isinstance(video, (list, tuple)):
            if len(video) != 1:
                raise TypeError("frames takes one video. Use await stimma.video.look(clips) for a list of clips.")
            video = video[0]
        async with self._db_lock:
            media, _, _ = await self._resolve_take(video)
            source = Path(media.file_path)
        facts = await probe.probe_media(source)
        if facts.get("kind") != "clip" or not facts.get("duration"):
            raise ValueError("frames needs a video. Use stimma.video.look for audio or stills.")
        duration = float(facts["duration"])
        if times:
            at = [min(max(float(t), 0.0), max(0.0, duration - 0.02)) for t in list(times)[:12]]
        else:
            n = min(max(int(count), 1), 12)
            at = [(i + 0.5) * duration / n for i in range(n)]
        with tempfile.TemporaryDirectory(prefix="video-frames-") as tmp:
            strip = Path(tmp) / "strip.jpg"
            await render.render_frames_at(source, strip, times=at, duration=duration,
                                          width=facts.get("width") or 0, height=facts.get("height") or 0)
            data = await asyncio.to_thread(_frames_sheet, strip, at)
        root = _workspace_root(self._sdk)
        out = root / f"frames_{media.id}_{uuid.uuid4().hex[:6]}.jpg"
        await asyncio.to_thread(out.write_bytes, data)
        return _rel(self._sdk, out)

    async def beats(self, music: Any, *, loop_beats: int | None = None, at: float = 0.0,
                    until: float | None = None) -> dict[str, Any]:
        """The grid p.beats uses, without writing or rendering a program."""
        from productions.beats import MOST_SECONDS
        from productions.program import Take, _num as seconds, music_cycle

        await self._require_on()
        at = seconds(at, "beats at", minimum=0.0)
        if until is not None:
            until = seconds(until, "beats until", minimum=at, maximum=at + MOST_SECONDS)
        async with self._db_lock:
            media, _, _ = await self._resolve_take(music)
        record = await B.take_record(media, take_id="t1", label=None, marks=None)
        if record["kind"] != "audio" or not record["duration"]:
            raise ValueError("beats needs an audio take with a known duration")
        take = Take("music", "audio", record)
        cycle = music_cycle(take, loop_beats)
        if until is None:
            until = at + min(MOST_SECONDS, take.heard[1] - take.heard[0] if take.heard else take.duration)
        return {
            "bpm": take.bpm, "beats": [t for t in cycle.beat_times(at) if t < until],
            "loop_beats": cycle.loop_beats, "period": round(cycle.period, 6),
            "crossfade": round(cycle.crossfade, 4), "measured": bool(cycle.offsets),
        }

    # -- shared steps -------------------------------------------------------

    async def look(self, *clips: Any, count: int | None = None) -> str:
        """Facts and frames of several clips at once: length, size, how loud each is and when it is heard, and pictures of them."""
        from productions import probe, render

        flat = [c for clip in clips for c in (clip if isinstance(clip, (list, tuple)) else [clip])]
        if not flat:
            raise ValueError("look needs at least one clip")
        if len(flat) > 40:
            raise ValueError(f"look takes up to 40 clips, sounds or stills at once. Split these {len(flat)} into batches.")
        async with self._db_lock:
            takes = [await self._resolve_take(c) for c in flat]
        gate = asyncio.Semaphore(4)
        n = min(max(int(count), 1), 8) if count else 5

        async def one(item: MediaItem, strip: Path):
            async with gate:
                source = Path(item.file_path)
                facts = await probe.probe_media(source)
                sound = await probe.sound_facts(source, facts.get("duration")) if facts.get("has_audio") else None
                if sound and sound.get("lufs") is not None:
                    sound = {**sound, "loudest": probe.loudest_second(await probe.sound_peaks(source))}
                if facts.get("kind") == "audio":
                    if not B.spoken_words(item):
                        facts = {**facts, "rhythm": await find_beats(source)}
                    return facts, sound, None
                duration = float(facts.get("duration") or 0.0)
                if facts.get("kind") == "clip" and duration:
                    times = [(i + 0.5) * duration / n for i in range(n)]
                    await render.render_frames_at(source, strip, times=times, duration=duration,
                                                  width=facts.get("width") or 0, height=facts.get("height") or 0,
                                                  frame_height=_row_height(facts, n))
                    return facts, sound, times
                return facts, sound, None

        with tempfile.TemporaryDirectory(prefix="video-look-") as tmp:
            strips = [Path(tmp) / f"{i}.jpg" for i in range(len(takes))]
            found = await asyncio.gather(*(one(m, p) for (m, _, _), p in zip(takes, strips)))
            lines, rows, stills = [], [], []
            for (item, label, _), strip, (facts, sound, times) in zip(takes, strips, found):
                said = [facts["kind"]]
                if facts.get("duration"):
                    said.append(f"{_num(facts['duration'])} s")
                if facts.get("width"):
                    said.append(f"{facts['width']}x{facts['height']}")
                if facts.get("fps"):
                    said.append(f"{facts['fps']:g} fps")
                if facts["kind"] != "still":
                    said.append(describe_sound(sound) or ("sound" if facts.get("has_audio") else "no sound"))
                    if sound and sound.get("lufs") is not None and facts.get("duration") and (
                            sound["from"] > 0.1 or sound["to"] < facts["duration"] - 0.1):
                        said.append(f"heard {_num(sound['from'])}-{_num(sound['to'])} s")
                    if facts.get("rhythm"):
                        said.append(f"{facts['rhythm']['bpm']:g} beats a minute, the first at {facts['rhythm']['beats'][0]:.2f} s")
                    if facts["kind"] == "clip" and sound and sound.get("loudest") is not None:
                        said.append(f"loudest at {sound['loudest']:.1f} s")
                file = item.original_filename or ""
                title = str(label or (file if not file.startswith("gen_job_") else ""))
                lines.append(f"media {item.id}{f' ({title})' if title else ''}: " + ", ".join(said))
                name = f"media {item.id}" + (f" {title[:24]}" if title else "")
                if times:
                    rows.append((name, strip, times))
                elif facts["kind"] == "still":
                    stills.append((name, Path(item.file_path)))
            sheets = await asyncio.to_thread(_look_sheets, rows) if rows else []
            if stills:
                sheets.extend(await asyncio.to_thread(_still_sheets, stills))
        if sheets:
            stem, names = uuid.uuid4().hex[:6], []
            for i, data in enumerate(sheets):
                out = _workspace_root(self._sdk) / f"look_{stem}{f'_{i + 1}' if len(sheets) > 1 else ''}.jpg"
                await asyncio.to_thread(out.write_bytes, data)
                names.append(_rel(self._sdk, out))
            lines.append(f"Clip rows then still grids in input order. Use view_image {', '.join(map(repr, names))} "
                         "with detail='high' for each page.")
            if len(rows) + len(stills) > 3:
                lines.append("Keep media ids, picks, rejections and trims in stimma.state['shots'] for later calls.")
        return "\n".join(lines)

    async def tighten(self, voice: Any) -> str:
        """The voice without its long pauses, as a new workspace file; the same file name when it had none."""
        from productions import probe

        async with self._db_lock:
            media = await self._media_for(voice)
        out = _workspace_root(self._sdk) / f"voice_{media.id}_{uuid.uuid4().hex[:6]}.wav"
        before, after = await probe.tighten(Path(media.file_path), out)
        if after >= before:
            raise ValueError(f"Media {media.id} has no long pauses to take out")
        print(f"{before:.1f} s -> {after:.1f} s")
        return _rel(self._sdk, out)

    async def _measured(self, timeline: dict[str, Any]) -> dict[int, dict[str, Any] | None]:
        """How loud each clip and sound in use is, by media id."""
        from productions import probe

        lengths = {
            int(it["media_id"]): it.get("media_duration")
            for track in timeline.get("tracks") or [] for it in track.get("items") or []
            if it.get("media_id") and not it.get("mute") and not it.get("hold")
            and (it.get("kind") == "audio" or (it.get("kind") == "clip" and it.get("has_audio") and track.get("id") == "V1"))
        }
        if not lengths:
            return {}
        async with self._db_lock:
            paths = await B.resolve_media_paths(self._sdk.session, list(lengths))
        gate = asyncio.Semaphore(4)

        async def one(media_id: int):
            async with gate:
                path = paths.get(media_id)
                return media_id, await probe.sound_facts(path, lengths[media_id]) if path else None

        return dict(await asyncio.gather(*(one(m) for m in lengths)))

    async def _heard_summary(self, timeline: dict[str, Any], fresh: dict[str, list[str]] | None = None) -> dict[str, Any]:
        """The summary with how each part sounds, and the new takes nothing plays; measuring never stops a check or a save."""
        summary = self._summary(timeline)
        try:
            await asyncio.to_thread(add_lines, summary, timeline)
        except Exception:  # a count of lines is a help, never a reason to stop
            pass
        chosen = {name: (info or {}).get("chosen") for name, info in (summary.get("slots") or {}).items()}
        waiting = {name: ids for name, ids in (fresh or {}).items() if ids and chosen.get(name) not in ids}
        if waiting:
            summary["not_playing"] = waiting
        try:
            add_sound(summary, timeline, await self._measured(timeline))
        except Exception:
            from core.logging import get_logger

            get_logger(__name__).warning("could not measure the sound", exc_info=True)
        return summary

    async def _require_on(self) -> None:
        from productions.switch import productions_enabled

        if not await productions_enabled(self._sdk.session):
            raise RuntimeError("Building videos from clips with a program is turned off in Settings.")

    async def _media_for(self, value: Any) -> MediaItem:
        from agent.v2.draw_sdk import _ingest_input_file, _resolve_read_path

        session = self._sdk.session
        if isinstance(value, ToolResult):
            if value.media_id is not None:
                value = int(value.media_id)
            else:
                path = _resolve_read_path(self._sdk, value.path)
                if not path.is_file():
                    raise FileNotFoundError(f"Clip file not found: {value.path}")
                value = await _ingest_input_file(self._sdk, path)
        elif isinstance(value, (str, os.PathLike)) and not (isinstance(value, str) and value.isdigit()):
            path = _resolve_read_path(self._sdk, value)
            if not path.is_file():
                raise FileNotFoundError(f"Clip file not found: {value}")
            value = await _ingest_input_file(self._sdk, path)
        elif isinstance(value, str):
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(
                f"A take is a tool result, a media id, a workspace path, {{'media_id': ...}} or {{'media': ..., 'label': ...}}. "
                f"Got {type(value).__name__}."
            )
        media = await session.get(MediaItem, value)
        if media is None or media.deleted_at is not None or not media.file_path or not Path(media.file_path).is_file():
            raise ValueError(f"Media {value} is not available as a take")
        return media

    async def _resolve_take(self, value: Any) -> tuple[MediaItem, str | None, Any]:
        label = marks = None
        if isinstance(value, dict) and not isinstance(value, MediaRecord) and "media" in value:
            label, marks, value = value.get("label"), value.get("marks"), value["media"]
        elif isinstance(value, dict) and "media_id" in value:
            label, marks, value = value.get("label"), value.get("marks"), value["media_id"]
        return await self._media_for(value), label, marks

    async def _apply_slots(self, slots: dict[str, Any], requested: dict[str, Any] | None) -> dict[str, Any]:
        out = dict(slots)
        patience = B.Patience()
        for name, spec in (requested or {}).items():
            if not isinstance(name, str) or not name:
                raise ValueError("Slot names must be non-empty strings")
            replace = False
            if isinstance(spec, dict) and set(spec) == {"replace"}:
                replace, spec = True, spec["replace"]
            entries = list(spec) if isinstance(spec, (list, tuple)) else [spec]
            resolved = [await self._resolve_take(entry) for entry in entries]
            out[name] = await B.add_takes(out.get(name), resolved, replace=replace, session=self._sdk.session, patience=patience)
        return out

    @staticmethod
    def _apply_choose(edits: dict[str, Any], slots: dict[str, Any], choose: dict[str, Any] | None) -> None:
        for name, which in (choose or {}).items():
            ids = B.take_ids(slots, name)
            if not ids:
                raise ValueError(f"choose: no slot named {name!r} with takes")
            if isinstance(which, int) and not isinstance(which, bool):
                if not -len(ids) <= which < len(ids):
                    raise ValueError(f"choose: slot {name!r} has {len(ids)} takes; index {which} is out of range")
                take_id = ids[which]
            elif str(which) in ids:
                take_id = str(which)
            else:
                raise ValueError(f"choose: slot {name!r} has takes {', '.join(ids)}; no {which!r}")
            edits.setdefault("takes", {})[name] = take_id

    async def _from_model(self, like: Any, state: dict[str, Any]) -> None:
        """Start from another video: its slots, and what the person made of its look by hand."""
        if isinstance(like, bool) or not isinstance(like, int):
            raise TypeError("like must be the asset id of the video to take after")
        session = self._sdk.session
        try:
            stored = await B.load_production_source(
                session, await B.current_media_id(session, like), get_current_profile())
        except B.ProductionSourceMissing:
            raise ValueError(f"Asset {like} is not a video") from None
        edits = B.merged_edits(stored.get("edits"), await B.get_draft(session, like))
        state["slots"] = dict(stored.get("slots") or {})
        state["edits"]["params"] = dict(edits.get("params") or {})
        for item, override in (edits.get("overrides") or {}).items():
            kept = {k: v for k, v in override.items() if k in LOOK_KEYS} if isinstance(override, dict) else {}
            if kept:
                state["edits"]["overrides"][item] = kept

    async def _prepare(self, *, slots, base, choose, like=None) -> dict[str, Any]:
        """Slots, effective edits and the base version for a run (holds the lock)."""
        profile = get_current_profile()
        session = self._sdk.session
        state: dict[str, Any] = {"slots": {}, "edits": B.empty_edits(), "base_asset_id": None,
                                 "base_media_id": None, "had_draft": False, "rules": None}
        if like is not None:
            if base is not None:
                raise ValueError("Give base= to change a video, or like= to make a new one after it, not both")
            await self._from_model(like, state)
            # Its clips make way for the new ones; what is not replaced (the music, say) stays.
            slots = {name: spec if isinstance(spec, dict) and set(spec) == {"replace"} else {"replace": spec}
                     for name, spec in (slots or {}).items()}
        if base is not None:
            if isinstance(base, bool) or not isinstance(base, int):
                raise TypeError("base must be the asset id of the video being changed")
            base_media_id = await B.current_media_id(session, base)
            try:
                stored = await B.load_production_source(session, base_media_id, profile)
            except B.ProductionSourceMissing:
                raise ValueError(f"Asset {base} is not a video") from None
            draft = await B.get_draft(session, base)
            state.update(
                slots=dict(stored.get("slots") or {}),
                edits=B.merged_edits(stored.get("edits"), draft),
                base_asset_id=int(base),
                base_media_id=base_media_id,
                had_draft=draft is not None,
                rules=stored.get("rules"),
            )
        before = {name: set(B.take_ids(state["slots"], name)) for name in slots or {}}
        state["slots"] = await self._apply_slots(state["slots"], slots)
        state["fresh"] = {name: [t for t in B.take_ids(state["slots"], name) if t not in had]
                          for name, had in before.items() if had}
        state["slots"] = await B.with_hand_clips(session, state["slots"], state["edits"])
        B.drop_stale_take_choices(state["edits"], state["slots"])
        self._apply_choose(state["edits"], state["slots"], choose)
        return state

    @staticmethod
    async def _run(source: str, filename: str, slots: dict[str, Any], edits: dict[str, Any],
                   rules: int | None = None) -> dict[str, Any]:
        from productions import runner

        try:
            return await runner.run_program(
                program_source=source, filename=Path(filename).name, slots=slots, edits=edits, timeout=_TIMEOUT_CHECK, rules=rules,
            )
        except runner.ProductionProgramError as exc:
            raise VideoProgramError(str(getattr(exc, "message", None) or exc), line=getattr(exc, "line", None),
                                    filename=filename) from None

    @staticmethod
    def _summary(timeline: dict[str, Any]) -> dict[str, Any]:
        from productions import runner

        summary = dict(runner.summarize_timeline(timeline) or {})
        summary.setdefault("orphans", list(timeline.get("orphans") or []))
        return summary

    # -- public -------------------------------------------------------------

    async def check(
        self,
        file: str | os.PathLike[str],
        *,
        slots: dict[str, Any] | None = None,
        base: int | None = None,
        choose: dict[str, Any] | None = None,
        like: int | None = None,
    ) -> dict[str, Any]:
        """Run the program and summarize the timeline (duration, items, takes, knobs, warnings). Renders nothing."""
        await self._require_on()
        source, filename = _read_program(self._sdk, file)
        async with self._db_lock:
            state = await self._prepare(slots=slots, base=base, choose=choose, like=like)
        timeline = await self._run(source, filename, state["slots"], state["edits"], state["rules"])
        return VideoCheck(await self._heard_summary(timeline, state.get("fresh")))

    async def save(
        self,
        file: str | os.PathLike[str],
        *,
        slots: dict[str, Any] | None = None,
        base: int | None = None,
        choose: dict[str, Any] | None = None,
        like: int | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
    ) -> VideoResult:
        """Run the program, render the video and save it with its program and takes."""
        await self._require_on()
        source, filename = _read_program(self._sdk, file)
        async with self._db_lock:
            state = await self._prepare(slots=slots, base=base, choose=choose, like=like)
        timeline = await self._run(source, filename, state["slots"], state["edits"], state["rules"])
        return await self._save_prepared(source, filename, state, timeline, title=title, tags=tags)

    async def _save_prepared(self, source, filename, state, timeline, *, title, tags) -> VideoResult:
        """Render and persist a checked timeline, including its editable source and take pins."""
        from agent.v2.draw_sdk import _write_bytes_confined
        from agent.v2.tools.library import save_workspace_file
        from productions import probe, render
        from scalable_image_worker import close_confined_root, open_confined_root_fd, run_with_dup_fd, unlink_confined_path

        session = self._sdk.session
        slots_now, edits = state["slots"], state["edits"]
        B.drop_program_order(edits, timeline)
        await B.plan_frames(timeline)
        used = B.used_take_media(timeline)
        async with self._db_lock:
            media_paths = await B.resolve_media_paths(session, [mid for _, mid in used])

        with tempfile.TemporaryDirectory(prefix="video-render-") as tmp:
            out_tmp = Path(tmp) / "out.mp4"
            facts = await render.render_timeline(
                timeline, media_paths=media_paths, out_path=out_tmp,
            )
            data = await asyncio.to_thread(out_tmp.read_bytes)
            whole = await probe.sound_facts(out_tmp, timeline.get("duration"))

        meta = {"width": timeline.get("width"), "height": timeline.get("height"), "fps": timeline.get("fps")}
        source_inputs = [{"media_id": mid, "role": f"take:{slot}"} for slot, mid in used]
        input_ids = [mid for _, mid in used]
        if state["base_media_id"] is not None and state["base_media_id"] not in input_ids:
            source_inputs.append({"media_id": state["base_media_id"], "role": "rerender_source"})
            input_ids.append(state["base_media_id"])
        params = {p.get("name"): p.get("value") for p in timeline.get("params") or [] if isinstance(p, dict)}
        provenance = {
            "tool_id": B.TOOL_ID,
            "task_type": B.TOOL_ID,
            "parameters": {"program": filename, **params, **({"title": title} if title else {})},
            "source_inputs": source_inputs,
            "source_media_ids": input_ids,
        }

        async def _attach(db_session, media_item: MediaItem) -> None:
            # The library shows its length and shape at once, not after it was looked at.
            media_item.width = media_item.width or int(facts.get("width") or timeline.get("width") or 0)
            media_item.height = media_item.height or int(facts.get("height") or timeline.get("height") or 0)
            media_item.duration = media_item.duration or facts.get("duration") or timeline.get("duration")
            await B.attach_production_source(
                db_session, media=media_item, profile_id=get_current_profile(),
                program_source=source, filename=filename, meta=meta,
                edits=edits, slots=slots_now, timeline=timeline,
            )

        root_fd = open_confined_root_fd(self._sdk.workspace_dir)
        rel: Path | None = None
        try:
            rel = _reserve(self._sdk, root_fd, title or Path(filename).stem, ".mp4")
            try:
                await run_with_dup_fd(_write_bytes_confined, root_fd, rel, data)
                async with self._db_lock:
                    saved_raw = await save_workspace_file(
                        session=session,
                        path=str(_workspace_root(self._sdk) / rel),
                        workspace_dir=self._sdk.workspace_dir,
                        save_tags=tags,
                        provenance=provenance,
                        project_id=self._sdk.project_id,
                        metadata_source="agent_v2_video",
                        materialize_asset=False,
                        sources=input_ids or None,
                        chat_id=self._sdk.chat_id,
                        before_commit=_attach,
                        source_bytes=data,
                    )
                if saved_raw.startswith("Error:"):
                    raise RuntimeError(saved_raw)
                media_id = int(json.loads(saved_raw)["media_id"])
            except BaseException:
                unlink_confined_path(root_fd, rel)
                raise
        finally:
            close_confined_root(root_fd)

        summary = await self._heard_summary(timeline, state.get("fresh"))
        if whole and whole.get("lufs") is not None:
            summary["sound"] = f"The whole video sounds at {whole['lufs']:.0f} LUFS, peak {whole['peak'] or 0:.0f} dB."
        elif whole:
            summary["sound"] = "The whole video is silent."
        result = VideoResult(
            path=rel,
            width=int(facts.get("width") or timeline.get("width") or 0) or None,
            height=int(facts.get("height") or timeline.get("height") or 0) or None,
            tool_name=B.TOOL_ID,
            parameters=provenance["parameters"],
            duration_ms=int(facts.get("ms") or 0),
            media_id=media_id,
            task_type=B.TOOL_ID,
            input_media_ids=input_ids,
            duration=facts.get("duration", timeline.get("duration")),
            fps=facts.get("fps", timeline.get("fps")),
            summary=summary,
            orphans=list(timeline.get("orphans") or []),
            base_asset_id=state["base_asset_id"],
            program=filename,
            title=title,
        )
        self._sdk._tool_results.append(result)
        return result

    async def fetch(self, *, asset_id: int, dest: str | os.PathLike[str] | None = None) -> dict[str, Any]:
        """Write a saved video's program into the workspace; return its slots, takes, edits, draft and timeline."""
        from agent.v2.draw_sdk import _resolve_write_path

        await self._require_on()
        if isinstance(asset_id, bool) or not isinstance(asset_id, int):
            raise TypeError("asset_id must be an int")
        session = self._sdk.session
        async with self._db_lock:
            media_id = await B.current_media_id(session, asset_id)
            try:
                stored = await B.load_production_source(session, media_id, get_current_profile())
            except B.ProductionSourceMissing:
                raise ValueError(f"Asset {asset_id} is not a video") from None
            draft = await B.get_draft(session, asset_id)
            if draft is not None:  # only what the current version has not already saved
                draft = B.prune_draft(stored.get("edits"), draft)
                draft = draft if B.has_edits(draft) else None
        source = str(stored.get("program_source") or "")

        root = _workspace_root(self._sdk)
        if dest is not None:
            path = _resolve_write_path(self._sdk, dest)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        else:
            name = B.safe_program_name(stored.get("filename"))
            candidates = [root / name, root / f"{Path(name).stem}_{asset_id}.py"]
            path = None
            for cand in candidates:
                if cand.is_symlink():
                    continue
                if not cand.exists():
                    cand.write_text(source, encoding="utf-8")
                    path = cand
                    break
                if cand.is_file() and cand.read_text(encoding="utf-8") == source:
                    path = cand
                    break
            if path is None:
                path = root / f"{Path(name).stem}_{asset_id}_{uuid.uuid4().hex[:6]}.py"
                path.write_text(source, encoding="utf-8")

        effective = B.merged_edits(stored.get("edits"), draft)
        async with self._db_lock:
            slots = await B.with_hand_clips(session, stored.get("slots") or {}, effective)
        out: dict[str, Any] = {
            "path": _rel(self._sdk, path),
            "asset_id": int(asset_id),
            "media_id": media_id,
            "slots": {
                name: {
                    "kind": slot.get("kind"),
                    "chosen": (effective.get("takes") or {}).get(name)
                    or next((t.get("id") for t in slot.get("takes") or []), None),
                    "takes": [
                        {k: t.get(k) for k in ("id", "label", "media_id", "kind", "duration", "width", "height", "has_audio")}
                        for t in slot.get("takes") or []
                    ],
                }
                for name, slot in slots.items()
            },
            "edits": stored.get("edits"),
            "draft": draft,
        }
        try:
            timeline = await self._run(source, out["path"], slots, effective, stored.get("rules"))
            out["timeline"] = self._summary(timeline)
        except VideoProgramError as exc:
            out["timeline"] = None
            out["error"] = str(exc)
        return MediaRecord(out)


def _register() -> None:
    """Make ``stimma.video`` a namespace of the SDK (read by the code linter and the SDK bridge)."""
    from agent.v2.code_runtime import StimmaSDK

    StimmaSDK.NAMESPACES["video"] = StimmaVideoAPI


_register()
