"""Render a production timeline to an mp4 with one ffmpeg run.

The renderer reads only the timeline document (and the media and text pictures it names), and
does exactly what the player does:

* Time. Every start and length is a whole number of timeline frames. At timeline frame k of an
  item the picture is the source frame on screen at ``src_in + (k / fps - start) * speed``: the
  last frame whose timestamp is at or before that time. A held frame shows the frame on screen
  at ``src_in``. During a ``freeze`` (after the window's last frame) that last frame stays; a
  source that runs out goes on showing its last frame.
* Pictures. The ``crop`` rect of the source frame (cut in 4:4:4) is scaled to exactly fill
  ``box``, which always has the crop's shape. Items stack in track order: V1 items in order, then
  V2 layers, then dips, then text. A V1 item owns the whole frame, so its uncovered area shows
  ``background``; a V2 layer shows only its box.
* Transitions. A dissolve fades the incoming item in (opacity ramps linearly over its overlap
  with the previous item); a wipe reveals it left to right over the overlap; a dip of length d
  fades the color in over the last d/2 of the previous item and out over the first d/2 of the
  next. A layer follows the transition of the item it follows. Text fades in and out over its
  ``fade_in`` and ``fade_out``.
* Sound. Clip sound follows the retime with pitch kept, is silent on a held frame and during a
  freeze, crossfades linearly over a dissolve or wipe overlap and fades out and back in over a
  dip. Audio items take ``gain_db`` plus the envelope (linear in dB between points, constant
  outside them) and linear fades at both ends. Layers are silent unless unmuted, and then have
  no fades of their own.

Output: H.264 yuv420p + AAC, constant frame rate, exactly the timeline's size and fps, with
faststart, and always an audio stream.
"""

from __future__ import annotations

import asyncio
import math
from fractions import Fraction
import os
import shutil
import tempfile
import time
from pathlib import Path

SAMPLE_RATE = 48000
PREROLL = 0.5  # seconds decoded before a source window, so seeks never land past the last frame
FRAME_TOLERANCE = 0.001  # a frame stamped this little after a time counts as on screen at it
EPS = 1e-4
MAX_STDERR_BYTES = 64 * 1024
INLINE_GRAPH_LIMIT = 24000


class ProductionRenderError(Exception):
    pass


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def _hex(color: str | None, default: str = "000000") -> str:
    s = (color or "").lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6 or any(c not in "0123456789abcdefABCDEF" for c in s):
        s = default
    return "0x" + s.upper()


def _f(v: float) -> str:
    """A number for a filter argument: plain decimal, no exponent."""
    out = f"{float(v):.6f}".rstrip("0").rstrip(".")
    return out if out not in ("", "-0") else "0"


def _visible(box: dict, crop: dict, width: int, height: int):
    """The part of an item's box inside the frame, in whole pixels, and the crop that maps to it."""
    bx, by, bw, bh = float(box["x"]), float(box["y"]), float(box["w"]), float(box["h"])
    if bw <= 0 or bh <= 0:
        return None
    x0, y0 = max(0, round(bx)), max(0, round(by))
    x1, y1 = min(width, round(bx + bw)), min(height, round(by + bh))
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    cx, cy, cw, ch = (float(crop.get(k, d)) for k, d in (("x", 0), ("y", 0), ("w", 1), ("h", 1)))
    ncx = cx + cw * (x0 - bx) / bw
    ncy = cy + ch * (y0 - by) / bh
    ncw = cw * (x1 - x0) / bw
    nch = ch * (y1 - y0) / bh
    ncx, ncy = min(max(ncx, 0.0), 1.0), min(max(ncy, 0.0), 1.0)
    ncw, nch = max(1e-4, min(ncw, 1.0 - ncx)), max(1e-4, min(nch, 1.0 - ncy))
    return x0, y0, x1 - x0, y1 - y0, {"x": ncx, "y": ncy, "w": ncw, "h": nch}


def _atempo(speed: float) -> list[str]:
    out = []
    s = speed
    while s > 2.0:
        out.append("atempo=2")
        s /= 2.0
    while s < 0.5:
        out.append("atempo=0.5")
        s /= 0.5
    if abs(s - 1.0) > 1e-6:
        out.append(f"atempo={_f(s)}")
    return out


def _envelope_expr(gain_db: float, envelope: list[dict], start: float) -> str:
    """dB at local time t: gain plus the envelope, linear between points, constant outside."""
    pts = [(float(e["t"]) - start, float(e["db"])) for e in envelope or []]
    if not pts:
        return _f(gain_db)
    expr = _f(pts[-1][1])
    for i in range(len(pts) - 1, 0, -1):
        (t0, d0), (t1, d1) = pts[i - 1], pts[i]
        if t1 - t0 <= 1e-9:
            seg = _f(d1)
        else:
            seg = f"({_f(d0)}+(t-({_f(t0)}))*({_f((d1 - d0) / (t1 - t0))}))"
        expr = f"if(lt(t\\,{_f(t1)})\\,{seg}\\,{expr})"
    expr = f"if(lt(t\\,{_f(pts[0][0])})\\,{_f(pts[0][1])}\\,{expr})"
    return f"{_f(gain_db)}+{expr}"


class _Graph:
    def __init__(self, width: int, height: int, fps: float, frames: int):
        self.width, self.height, self.fps, self.frames = width, height, fps, frames
        self.duration = frames / fps
        self.inputs: list[list[str]] = []
        self.chains: list[str] = []
        self.n = 0
        self.item_inputs: dict[str, tuple[int, Path, float]] = {}
        # Sound channels per source file, when known (None: assume a sound stream exists).
        self.channels: dict[str, int] | None = None

    def sound_layout(self, path: Path) -> str | None:
        """Filters that bring a source's sound to 48 kHz stereo, or None when it has no sound."""
        ch = None if self.channels is None else self.channels.get(str(path), 0)
        if ch == 0:
            return None
        # Mono plays at full level on both sides, the way a browser plays it.
        mono = "pan=stereo|c0=c0|c1=c0," if ch == 1 else ""
        return f"aresample={SAMPLE_RATE},{mono}aformat=sample_fmts=fltp:sample_rates={SAMPLE_RATE}:channel_layouts=stereo"

    def label(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    def add_input(self, args: list[str]) -> int:
        self.inputs.append(args)
        return len(self.inputs) - 1


def _alpha_fx(g: _Graph, src: str, kind: str, duration: float, offset: float, vx: int, vw: int, vh: int,
              length: float, keep_alpha: bool = False) -> str:
    """Apply a dissolve (fade) or wipe (reveal) to a yuva stream that starts at local time 0.

    `offset` is when the transition starts in the stream's own time (a layer that starts before
    the item it follows waits for it).
    """
    if duration <= EPS or kind not in ("dissolve", "wipe"):
        return src
    out = g.label("fx")
    if kind == "dissolve":
        g.chains.append(f"[{src}]fade=t=in:st={_f(offset)}:d={_f(duration)}:alpha=1[{out}]")
        return out
    # Wipe: a mask strip [white | black] slides so the opaque part ends at p * frame width.
    W, F = g.width, g.fps
    mlen = length if keep_alpha else min(length, offset + duration + 2.0 / F)
    m1, m2, mask = g.label("mw"), g.label("mb"), g.label("mask")
    g.chains.append(f"color=c=white:s={W}x{vh}:r={_f(F)}:d={_f(mlen)},format=gray[{m1}]")
    g.chains.append(f"color=c=black:s={W}x{vh}:r={_f(F)}:d={_f(mlen)},format=gray[{m2}]")
    p = f"min(1\\,max(0\\,(t-{_f(offset)})/{_f(duration)}))"
    g.chains.append(f"[{m1}][{m2}]hstack=inputs=2,crop=w={vw}:h={vh}:x='{W}*(1-{p})+{vx}':y=0[{mask}]")
    if keep_alpha:
        # What is see-through in the picture stays so inside the wipe.
        pic, own, alpha, both = (g.label(n) for n in ("pic", "own", "alpha", "both"))
        g.chains.append(f"[{src}]split[{pic}][{own}]")
        g.chains.append(f"[{own}]alphaextract,format=gray[{alpha}]")
        g.chains.append(f"[{alpha}][{mask}]blend=all_mode=multiply:shortest=1[{both}]")
        src, mask = pic, both
    g.chains.append(f"[{src}][{mask}]alphamerge[{out}]")
    return out


def _source_frames(g: _Graph, item: dict, path: Path, frames: int) -> tuple[int, str, float]:
    """``(input index, filters, preroll)``: the item's source as timeline frames 0..frames-1.

    At local timeline time t the picture is the source frame on screen at source time
    ``src_in + t * speed``: the last frame whose timestamp is at or before it (a frame within
    ``FRAME_TOLERANCE`` after it counts as on screen, so timestamps rounded by the container
    still land on their own frame). A held frame is that frame at ``src_in``. During a freeze
    the last frame played stays, and a source that runs out goes on showing its last frame.
    """
    F = g.fps
    src_in = float(item.get("src_in") or 0.0)
    hold = bool(item.get("hold"))
    speed = 1.0 if hold else (float(item.get("speed") or 1.0) or 1.0)
    window = 0.0 if hold else max(0.0, float(item.get("src_out") or src_in) - src_in)
    media_duration = item.get("media_duration")
    # Seek a little early so the frame on screen at src_in is decoded, but never so late that
    # nothing is left (a held frame asked for past the end shows the last frame).
    seek_from = min(src_in, float(media_duration)) if media_duration else src_in
    seek = max(0.0, seek_from - PREROLL)
    preroll = src_in - seek
    args = ["-ss", _f(seek)] if seek > 0 else []
    args += ["-t", _f(preroll + window + 1.0)]
    idx = g.add_input(args + ["-i", str(path)])
    # A source that runs out before the window ends goes on showing its last frame. tpad comes
    # first on purpose: after setpts the stream has no frame rate, and ffmpeg 7 then clones nothing.
    shift = (f"tpad=stop_mode=clone:stop_duration={_f(preroll + window + 0.5)},"
             f"settb=AVTB,setpts='(PTS-{_f(preroll + FRAME_TOLERANCE)}/TB)/{_f(speed)}'")
    if hold:
        timing = f"{shift},fps={_f(F)}:start_time=0:round=up,trim=end_frame=1"
    else:
        played = max(1, frames - round(float(item.get("freeze") or 0.0) * F))
        timing = f"{shift},fps={_f(F)}:start_time=0:round=up,trim=end_frame={played}"
    return idx, timing, preroll


def _adjust_fx(adjust: dict | None) -> str:
    """Filters for a picture's adjustments. The player does the same with CSS filters (see `adjustFilter`)."""
    if not adjust:
        return ""
    b, c, s, w = (float(adjust.get(k) or 0.0) for k in ("brightness", "contrast", "saturation", "warmth"))
    steps = ["format=gbrap"]
    if b or c:
        gain, slope = 1 + b / 2, 1 + c / 2
        curve = f"clip((clip(val*{_f(gain)}\\,0\\,255)-127.5)*{_f(slope)}+127.5\\,0\\,255)"
        steps.append(f"lutrgb=r='{curve}':g='{curve}':b='{curve}'")
    if s:
        k = 1 + s
        luma = (0.213, 0.715, 0.072)
        rows = [[lu * (1 - k) + (k if i == j else 0.0) for j, lu in enumerate(luma)] for i in range(3)]
        steps.append("colorchannelmixer=" + ":".join(
            f"{o}{i}={_f(rows[r][j])}" for r, o in enumerate("rgb") for j, i in enumerate("rgb")))
    if w:
        steps.append(f"lutrgb=r='clip(val*{_f(1 + 0.15 * w)}\\,0\\,255)':b='clip(val*{_f(1 - 0.15 * w)}\\,0\\,255)'")
    return "," + ",".join(steps) + ",format=yuva444p"


def _move_fx(move: dict, frames: int, vw: int, vh: int) -> str:
    """Filters that move over a picture drawn larger than the `vw` by `vh` it is seen in (see `movedView`)."""
    far = 1 + float(move["amount"])
    a, b = move.get("span") or (0.0, 1.0)
    p = f"({_f(a)}+{_f(b - a)}*min(1\\,(on-1)/{max(1, frames - 1)}))"
    zoom = {"in": f"(1+{_f(far - 1)}*{p})", "out": f"({_f(far)}-{_f(far - 1)}*{p})"}.get(move["kind"], _f(far))
    x = {"left": f"(1-{p})", "right": p}.get(move["kind"], "0.5")
    left, top, size = f"(1-1/{zoom})*{x}", f"(1-1/{zoom})*0.5", f"1/{zoom}"
    xs, ys = (f"W*{left}", f"W*({left}+{size})"), (f"H*{top}", f"H*({top}+{size})")
    corners = ":".join(f"x{n}='{xs[n % 2]}':y{n}='{ys[n // 2]}'" for n in range(4))
    return f",perspective={corners}:eval=frame:interpolation=cubic,scale={vw}:{vh}:flags=bicubic,setsar=1"


def _picture_stream(g: _Graph, item: dict, path: Path, *, full_frame: bool, background: str,
                    fx: tuple[str, float, float]) -> tuple[str, int, int] | None:
    """A stream of the item's picture with timestamps on the timeline, and where it overlays."""
    W, H, F = g.width, g.height, g.fps
    vis = _visible(item["box"], item.get("crop") or {}, W, H)
    if vis is None:
        return None
    vx, vy, vw, vh, crop = vis
    D = float(item["duration"])
    start = float(item["start"])
    frames = max(1, round(D * F))
    still = item.get("kind") == "still"
    hold = bool(item.get("hold")) or still
    # Crop in 4:4:4, so the edges land where the player puts them (no half chroma sample shift).
    cx, cy, cw, ch = (_f(crop[k]) for k in ("x", "y", "w", "h"))
    move = item.get("move") if frames > 1 else None
    # A picture that is moved over is drawn as large as it gets, so it stays sharp up close.
    far = 1 + float(move["amount"]) if move else 1.0
    moving = _move_fx(move, frames, vw, vh) if move else ""
    geometry = (f"format=yuva444p,crop=w='max(1\\,min(iw-round(iw*{cx})\\,round(iw*{cw})))'"
                f":h='max(1\\,min(ih-round(ih*{cy})\\,round(ih*{ch})))'"
                f":x='round(iw*{cx})':y='round(ih*{cy})':exact=1,"
                f"scale={round(vw * far)}:{round(vh * far)}:flags=bicubic,setsar=1{_adjust_fx(item.get('adjust'))}")
    if hold:
        pic = g.label("pic")
        if still:
            idx = g.add_input(["-i", str(path)])
            g.chains.append(f"[{idx}:v]trim=end_frame=1,setpts=PTS-STARTPTS,{geometry}[{pic}]")
        else:
            idx, timing, _ = _source_frames(g, item, path, frames)
            g.chains.append(f"[{idx}:v]{timing},{geometry}[{pic}]")
        if move:
            looped, seen = g.label("loop"), g.label("seen")
            g.chains.append(f"[{pic}]loop=loop={frames - 1}:size=1:start=0,setpts=N/({_f(F)}*TB),"
                            f"trim=end_frame={frames}{moving}[{seen}]")
            pic, ox, oy = seen, vx, vy
            if full_frame:
                bg = g.label("bg")
                g.chains.append(f"color=c={background}:s={W}x{H}:r={_f(F)}:d={_f(D)},format=yuva444p[{bg}]")
                g.chains.append(f"[{bg}][{pic}]overlay=x={vx}:y={vy}:format=yuv444,"
                                f"trim=end_frame={frames},format=yuva444p[{looped}]")
                pic, ox, oy = looped, 0, 0
        elif full_frame:
            bg, flat = g.label("bg"), g.label("flat")
            g.chains.append(f"color=c={background}:s={W}x{H}:r={_f(F)}:d=1,format=yuva444p[{bg}]")
            g.chains.append(f"[{bg}][{pic}]overlay=x={vx}:y={vy}:format=yuv444:shortest=1,"
                            f"trim=end_frame=1,format=yuva444p[{flat}]")
            pic, ox, oy = flat, 0, 0
        else:
            ox, oy = vx, vy
        stream = pic
        if not move:
            stream = g.label("loop")
            g.chains.append(f"[{pic}]loop=loop={frames - 1}:size=1:start=0,setpts=N/({_f(F)}*TB),"
                            f"trim=end_frame={frames}[{stream}]")
    else:
        idx, timing, preroll = _source_frames(g, item, path, frames)
        g.item_inputs[item["id"]] = (idx, path, preroll)
        clip = g.label("clip")
        pad = ""
        if full_frame and (vx, vy, vw, vh) != (0, 0, W, H):
            pad = f",pad={W}:{H}:{vx}:{vy}:color={background}"
        g.chains.append(
            f"[{idx}:v]{timing},{geometry},"
            f"tpad=stop_mode=clone:stop_duration={_f(D + 1.0 / F)},trim=end_frame={frames}{moving}{pad}[{clip}]")
        stream = clip
        ox, oy = (0, 0) if full_frame else (vx, vy)
    if full_frame:
        vx, vw, vh = 0, W, H
    kind, tdur, offset = fx
    # A layer nobody touched looks as it did under the rules its video was saved with.
    by_hand = item.get("added") or (item.get("ov") or {}).get("place")
    stream = _alpha_fx(g, stream, kind, tdur, offset, vx, vw, vh, D, keep_alpha=not full_frame and bool(g.rules >= 5 or by_hand))
    # After the transition: a wipe's mask replaces alpha, opacity scales whatever alpha is left.
    opacity = float(item.get("opacity", 1.0))
    if opacity < 1.0 - EPS:
        op = g.label("op")
        g.chains.append(f"[{stream}]lutyuv=a='val*{_f(max(0.0, opacity))}'[{op}]")
        stream = op
    timed = g.label("at")
    g.chains.append(f"[{stream}]setpts=PTS+{_f(start)}/TB[{timed}]")
    return timed, ox, oy


def _overlay(g: _Graph, base: str, top: str, x: int, y: int, start: float, end: float) -> str:
    out = g.label("v")
    half = 0.5 / g.fps
    g.chains.append(f"[{base}][{top}]overlay=x={x}:y={y}:format=yuv444:eof_action=pass:repeatlast=0:"
                    f"enable='gte(t\\,{_f(start - half)})*lt(t\\,{_f(end - half)})'[{out}]")
    return out


def _dip(g: _Graph, base: str, color: str | None, start: float, length: float, direction: str) -> str:
    """The dip color over the whole frame from `start` for `length`, fading in or out."""
    # A frame longer than it is shown: a length just under whole frames would leave its last one out.
    W, H, F = g.width, g.height, g.fps
    dip, timed = g.label("dip"), g.label("at")
    g.chains.append(f"color=c={_hex(color)}:s={W}x{H}:r={_f(F)}:d={_f(length + 1 / F)},format=yuva444p,"
                    f"fade=t={direction}:st=0:d={_f(length)}:alpha=1[{dip}]")
    g.chains.append(f"[{dip}]setpts=PTS+{_f(start)}/TB[{timed}]")
    return _overlay(g, base, timed, 0, 0, start, start + length)


def _clip_sound(g: _Graph, item: dict, fade_in: float, fade_out: float) -> str | None:
    if item.get("kind") != "clip" or item.get("hold") or item.get("mute") or not item.get("has_audio"):
        return None
    if item["id"] not in g.item_inputs:
        return None
    idx, path, preroll = g.item_inputs[item["id"]]
    layout = g.sound_layout(path)
    if layout is None:
        return None
    D = float(item["duration"])
    if D < 0.01:
        return None
    window = float(item["src_out"]) - float(item["src_in"])
    speed = float(item.get("speed") or 1.0) or 1.0
    parts = [f"[{idx}:a]asetpts=PTS-STARTPTS", f"atrim=start={_f(preroll)}:end={_f(preroll + window)}",
             "asetpts=PTS-STARTPTS", layout]
    parts += _atempo(speed)
    parts += [f"apad=whole_dur={_f(D)}", f"atrim=end={_f(D)}"]
    vol = float(item.get("volume_db") or 0.0)
    if abs(vol) > 1e-6:
        parts.append(f"volume={_f(vol)}dB")
    if fade_in > EPS:
        parts.append(f"afade=t=in:st=0:d={_f(fade_in)}:curve=tri")
    if fade_out > EPS:
        parts.append(f"afade=t=out:st={_f(max(0.0, D - fade_out))}:d={_f(fade_out)}:curve=tri")
    parts.append(f"adelay=delays={int(round(float(item['start']) * 1000))}:all=1")
    out = g.label("ca")
    g.chains.append(",".join(parts) + f"[{out}]")
    return out


def _audio_item(g: _Graph, item: dict, path: Path) -> str | None:
    length = float(item["duration"])
    layout = g.sound_layout(path)
    if length < 0.01 or layout is None:
        return None
    args = []
    if float(item["src_in"]) > 0:
        args += ["-ss", _f(item["src_in"])]
    args += ["-t", _f(length + 0.1)]
    idx = g.add_input(args + ["-i", str(path)])
    start = float(item["start"])
    gain = _envelope_expr(float(item.get("gain_db") or 0.0), item.get("envelope") or [], start)
    parts = [f"[{idx}:a]asetpts=PTS-STARTPTS", layout, f"apad=whole_dur={_f(length)}",
             f"atrim=end={_f(length)}", f"volume='pow(10\\,({gain})/20)':eval=frame"]
    fi, fo = float(item.get("fade_in") or 0), float(item.get("fade_out") or 0)
    if fi > EPS:
        parts.append(f"afade=t=in:st=0:d={_f(fi)}:curve=tri")
    if fo > EPS:
        parts.append(f"afade=t=out:st={_f(max(0.0, length - fo))}:d={_f(fo)}:curve=tri")
    parts.append(f"adelay=delays={int(round(start * 1000))}:all=1")
    out = g.label("aa")
    g.chains.append(",".join(parts) + f"[{out}]")
    return out


async def _channel_count(path: Path) -> int:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 2
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels", "-of", "csv=p=0",
        str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 2
    try:
        return int((out or b"").decode().strip().split(",")[0] or 0)
    except ValueError:
        return 0


async def _sound_channels(timeline: dict, media_paths: dict) -> dict[str, int]:
    """Sound channel counts of every source whose sound the render may use."""
    wanted: set[str] = set()
    for track in timeline.get("tracks") or []:
        for item in track.get("items") or []:
            if item.get("kind") == "audio" or (item.get("kind") == "clip" and item.get("has_audio")
                                               and not item.get("hold") and not item.get("mute")):
                path = media_paths.get(item.get("media_id"))
                if path is not None:
                    wanted.add(str(path))
    counts = {}
    for path in sorted(wanted):
        counts[path] = await _channel_count(Path(path))
    return counts


def _track(timeline: dict, track_id: str) -> list[dict]:
    for t in timeline.get("tracks") or []:
        if t.get("id") == track_id:
            return list(t.get("items") or [])
    return []


def _drawn(g: _Graph, cur: str, item: dict, frame_path, start: float, dur: float) -> str:
    """A drawn element: its frames, each the size of its rect, laid over the picture at the rect."""
    fr = item["frames"]
    rect = fr["rect"]
    keys = [k for k in fr.get("full") or []]
    F = g.fps
    seq = item.get("_sequence")
    t, timed = g.label("drw"), g.label("at")
    # Whole frames, counted in a time base of exactly one frame: a start written in seconds (2/24 as
    # 0.083333) can land a tick early and show the next picture first.
    rate = Fraction(F).limit_denominator(1001)
    tb = f"{rate.denominator}/{rate.numerator}"
    first = round(start * F)
    count = max(1, round(dur * F))
    if seq:
        # One picture per frame, already moved and changed as the player shows it.
        rect = seq["rect"]
        idx = g.add_input(["-framerate", f"{rate.numerator}/{rate.denominator}", "-start_number", "0",
                           "-i", str(seq["pattern"])])
        head = f"[{idx}:v]format=yuva444p,settb={tb},setpts=N,trim=end_frame={count}"
    else:
        if len(keys) != 1:
            raise ProductionRenderError(f"'{item['id']}' changes over time but has no frames laid out for export")
        path = Path(item.get("_still") or frame_path(keys[0]))
        if not path.is_file():
            raise ProductionRenderError(f"the frames for '{item['id']}' are missing")
        idx = g.add_input(["-i", str(path)])
        head = f"[{idx}:v]format=yuva444p,loop=loop={count}:size=1:start=0,settb={tb},setpts=N,trim=end_frame={count}"
    fades = ""
    fi, fo = float(item.get("fade_in") or 0.0), float(item.get("fade_out") or 0.0)
    if fi > EPS:
        fades += f",fade=t=in:st=0:d={_f(fi)}:alpha=1"
    if fo > EPS:
        fades += f",fade=t=out:st={_f(max(0.0, dur - fo))}:d={_f(fo)}:alpha=1"
    g.chains.append(f"{head}{fades}[{t}]")
    g.chains.append(f"[{t}]setpts=PTS+{first}[{timed}]")
    return _overlay(g, cur, timed, int(rect["x"]), int(rect["y"]), first / F, (first + count) / F)


def build_graph(timeline: dict, *, media_paths: dict[int, Path], text_dir: Path,
                channels: dict[str, int] | None = None, frame_path=None) -> _Graph:
    """The ffmpeg inputs and filter graph for a timeline (pure; nothing runs).

    `channels` maps a source path to its number of sound channels (0: no sound stream).
    """
    W, H = int(timeline["width"]), int(timeline["height"])
    F = float(timeline["fps"])
    if frame_path is None:
        from productions.frames import frame_path
    if W < 2 or H < 2 or W % 2 or H % 2:
        raise ProductionRenderError(f"the frame size must be even, got {W}x{H}")
    if not 0 < F <= 240:
        raise ProductionRenderError(f"unsupported frame rate {F}")
    frames = max(1, round(float(timeline.get("duration") or 0.0) * F))
    g = _Graph(W, H, F, frames)
    g.channels = channels
    g.rules = int(timeline.get("rules") or 1)
    background = _hex(timeline.get("background"))
    D = g.duration
    half_frame = 0.5 / F

    def media(item: dict) -> Path:
        mid = item.get("media_id")
        path = media_paths.get(mid) if mid is not None else None
        if path is None and mid is not None:
            path = media_paths.get(str(mid))  # type: ignore[call-overload]
        if path is None:
            raise ProductionRenderError(f"the media for '{item['id']}' (media {mid}) is not available")
        return Path(path)

    g.chains.append(f"color=c={background}:s={W}x{H}:r={_f(F)}:d={_f(D)},format=yuv444p[base]")
    cur = "base"
    sounds: list[str] = []
    v1 = [i for i in _track(timeline, "V1") if float(i.get("duration") or 0) >= half_frame]
    by_id = {i["id"]: i for t in timeline.get("tracks") or [] for i in t.get("items") or []}

    for n, item in enumerate(v1):
        start, dur = float(item["start"]), float(item["duration"])
        if start >= D:
            continue
        tr = item.get("transition") or {}
        kind, tdur = tr.get("kind", "cut"), float(tr.get("duration") or 0.0)
        if item.get("kind") == "card":
            card = g.label("card")
            g.chains.append(f"color=c={_hex(item.get('color'))}:s={W}x{H}:r={_f(F)}:d={_f(dur)},format=yuva444p[{card}]")
            s = _alpha_fx(g, card, kind, tdur, 0.0, 0, W, H, dur)
            timed = g.label("at")
            g.chains.append(f"[{s}]setpts=PTS+{_f(start)}/TB[{timed}]")
            cur = _overlay(g, cur, timed, 0, 0, start, start + dur)
            continue
        placed = _picture_stream(g, item, media(item), full_frame=True, background=background,
                                 fx=(kind, tdur, 0.0))
        if placed is None:
            # Nothing of the picture is inside the frame: the item still owns the frame.
            bg = g.label("card")
            g.chains.append(f"color=c={background}:s={W}x{H}:r={_f(F)}:d={_f(dur)},format=yuva444p[{bg}]")
            s = _alpha_fx(g, bg, kind, tdur, 0.0, 0, W, H, dur)
            timed = g.label("at")
            g.chains.append(f"[{s}]setpts=PTS+{_f(start)}/TB[{timed}]")
            cur = _overlay(g, cur, timed, 0, 0, start, start + dur)
        else:
            stream, x, y = placed
            cur = _overlay(g, cur, stream, x, y, start, start + dur)
        fade_in = tdur if kind in ("dissolve", "wipe") else (tdur / 2 if kind == "dip" else 0.0)
        nxt = v1[n + 1] if n + 1 < len(v1) else None
        fade_out = 0.0
        if nxt is not None:
            ntr = nxt.get("transition") or {}
            if ntr.get("kind") in ("dissolve", "wipe"):
                fade_out = float(ntr.get("duration") or 0.0)
        out = item.get("out") or {}
        if out.get("kind") == "dip":
            fade_out = max(fade_out, float(out.get("duration") or 0.0))
        snd = _clip_sound(g, item, fade_in, fade_out)
        if snd:
            sounds.append(snd)

    for item in _track(timeline, "V2"):
        start, dur = float(item["start"]), float(item["duration"])
        if dur < half_frame or start >= D:
            continue
        main = by_id.get(item.get("follows")) or item
        tr = main.get("transition") or {}
        kind, tdur = tr.get("kind", "cut"), float(tr.get("duration") or 0.0)
        offset = max(0.0, float(main.get("start", start)) - start)
        placed = _picture_stream(g, item, media(item), full_frame=False, background=background,
                                 fx=(kind, tdur, offset))
        if placed is not None:
            stream, x, y = placed
            cur = _overlay(g, cur, stream, x, y, start, start + dur)
        snd = _clip_sound(g, item, 0.0, 0.0)
        if snd:
            sounds.append(snd)

    # A dip fades the outgoing item to its color over the first half, and the incoming item up
    # from it over the second half. Layers under it are dipped too; text fades on its own.
    for item in v1:
        out = item.get("out") or {}
        if out.get("kind") == "dip" and float(out.get("duration") or 0.0) >= half_frame:
            half = float(out["duration"])
            end = float(item["start"]) + float(item["duration"])
            cur = _dip(g, cur, out.get("color"), end - half, half, "in")
        tr = item.get("transition") or {}
        if tr.get("kind") == "dip" and float(tr.get("duration") or 0.0) / 2 >= half_frame:
            cur = _dip(g, cur, tr.get("color"), float(item["start"]), float(tr["duration"]) / 2, "out")

    for item in _track(timeline, "text"):
        start, dur = float(item["start"]), float(item["duration"])
        if dur < half_frame or start >= D:
            continue
        if item.get("frames"):
            cur = _drawn(g, cur, item, frame_path, start, dur)
            continue
        image = item.get("image") or {}
        key = image.get("key")
        if not key:
            raise ProductionRenderError(f"text '{item['id']}' has no rendered picture")
        path = Path(text_dir) / f"{key}.png"
        if not path.is_file():
            raise ProductionRenderError(f"the picture for text '{item['id']}' is missing")
        idx = g.add_input(["-i", str(path)])
        count = max(1, math.ceil(dur * F - 1e-6)) + 1
        t, timed = g.label("txt"), g.label("at")
        fades = ""
        fi, fo = float(item.get("fade_in") or 0.0), float(item.get("fade_out") or 0.0)
        if fi > EPS:
            fades += f",fade=t=in:st=0:d={_f(fi)}:alpha=1"
        if fo > EPS:
            fades += f",fade=t=out:st={_f(max(0.0, dur - fo))}:d={_f(fo)}:alpha=1"
        g.chains.append(f"[{idx}:v]format=yuva444p,scale={W}:{H},loop=loop={count - 1}:size=1:start=0,"
                        f"setpts=N/({_f(F)}*TB),trim=end={_f(dur)}{fades}[{t}]")
        g.chains.append(f"[{t}]setpts=PTS+{_f(start)}/TB[{timed}]")
        cur = _overlay(g, cur, timed, 0, 0, start, start + dur)

    g.chains.append(f"[{cur}]trim=end_frame={frames},format=yuv420p[vout]")

    for item in _track(timeline, "audio"):
        if float(item["start"]) >= D:
            continue
        if item.get("media_id") is None or item.get("mute"):
            continue
        snd = _audio_item(g, item, media(item))
        if snd:
            sounds.append(snd)
    g.chains.append(f"anullsrc=r={SAMPLE_RATE}:cl=stereo,atrim=end={_f(D)},aformat=sample_fmts=fltp[silence]")
    if sounds:
        ins = "[silence]" + "".join(f"[{s}]" for s in sounds)
        g.chains.append(f"{ins}amix=inputs={len(sounds) + 1}:duration=first:normalize=0:dropout_transition=0,"
                        f"{_ceiling(timeline)}atrim=end={_f(D)}[aout]")
    else:
        g.chains.append("[silence]anull[aout]")
    return g


def _ceiling(timeline: dict) -> str:
    """Voice, music and clips together can pass full scale; from rules 3 the peaks are held at -1 dB."""
    if int(timeline.get("rules") or 1) < 3:
        return ""
    return "alimiter=limit=0.891:attack=2:release=60:level=false:latency=true,"


async def render_timeline(timeline: dict, *, media_paths: dict[int, Path], text_dir: Path, out_path: Path,
                          timeout: float = 900.0) -> dict:
    """Render the timeline to out_path with one ffmpeg run."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise ProductionRenderError("ffmpeg is not installed")
    texts = [i for i in _track(timeline, "text") if float(i.get("duration") or 0) > 0]
    if any(i.get("draw") != "doodla" and (not (i.get("image") or {}).get("key")
                                          or not (Path(text_dir) / f"{i['image']['key']}.png").is_file())
           for i in texts):
        from productions.text import ensure_text_images

        ensure_text_images(timeline, Path(text_dir))
    if any(i.get("draw") == "doodla" for i in texts):
        from productions import frames

        if any(i.get("draw") == "doodla" and not i.get("frames") for i in texts):
            await asyncio.to_thread(frames.plan_timeline, timeline)
        await asyncio.to_thread(frames.ensure_full, timeline)

    with tempfile.TemporaryDirectory(prefix="stimma-production-render-") as tmp:
        if any(i.get("frames") for i in texts):
            from productions import frames

            def sequences():
                W, H, F = int(timeline["width"]), int(timeline["height"]), float(timeline["fps"])
                for it in texts:
                    if it.get("frames"):
                        seq = frames.sequence(it, W, H, F, Path(tmp))
                        if seq:
                            it["_sequence"] = seq
                        else:
                            it["_still"] = str(frames.still(it, Path(tmp)))

            await asyncio.to_thread(sequences)
        return await _run_ffmpeg(timeline, texts, media_paths=media_paths, text_dir=text_dir, out_path=out_path,
                                 timeout=timeout, tmp=tmp, ffmpeg=ffmpeg)


async def _run_ffmpeg(timeline, texts, *, media_paths, text_dir, out_path, timeout, tmp, ffmpeg) -> dict:
    channels = await _sound_channels(timeline, media_paths)
    g = build_graph(timeline, media_paths=media_paths, text_dir=text_dir, channels=channels)
    for it in texts:
        it.pop("_sequence", None)
        it.pop("_still", None)
    graph = ";\n".join(g.chains)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.stem}.{os.getpid()}.rendering.mp4")
    started = time.perf_counter()
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    for inp in g.inputs:
        args += inp
    if len(graph) > INLINE_GRAPH_LIMIT:
        script = Path(tmp) / "graph.txt"
        script.write_text(graph, encoding="utf-8")
        args += ["-/filter_complex", str(script)]
    else:
        args += ["-filter_complex", graph]
    args += ["-map", "[vout]", "-map", "[aout]",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-r", _f(g.fps), "-frames:v", str(g.frames),
             "-c:a", "aac", "-b:a", "192k", "-ar", str(SAMPLE_RATE), "-ac", "2",
             "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
    kwargs: dict = {"stdout": asyncio.subprocess.DEVNULL, "stderr": asyncio.subprocess.PIPE,
                    "stdin": asyncio.subprocess.DEVNULL}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*args, **kwargs)
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        tmp_out.unlink(missing_ok=True)
        raise ProductionRenderError(f"rendering took longer than {timeout:g}s and was stopped") from None
    except BaseException:
        proc.kill()
        await proc.wait()
        tmp_out.unlink(missing_ok=True)
        raise
    if proc.returncode != 0 or not tmp_out.is_file():
        tmp_out.unlink(missing_ok=True)
        tail = (stderr or b"")[-MAX_STDERR_BYTES:].decode("utf-8", "replace").strip()
        raise ProductionRenderError(f"ffmpeg failed (exit {proc.returncode}): {tail[-2000:]}")
    os.replace(tmp_out, out_path)
    return {"duration": round(g.frames / g.fps, 4), "width": g.width, "height": g.height,
            "fps": timeline["fps"], "ms": round((time.perf_counter() - started) * 1000, 1)}


async def render_frames_sprite(path: Path, out_path: Path, *, duration: float, width: int, height: int,
                               count: int, frame_height: int, timeout: float = 120.0) -> None:
    """A JPEG of `count` frames side by side, each `frame_height` tall at the clip's display shape.

    Frame i is the frame on screen at ``(i + 0.5) * duration / count``.
    """
    await render_frames_at(path, out_path, times=[(i + 0.5) * duration / count for i in range(count)], duration=duration,
                           width=width, height=height, frame_height=frame_height, timeout=timeout)


async def render_frames_at(path: Path, out_path: Path, *, times: list[float], duration: float, width: int, height: int,
                           frame_height: int | None = None, timeout: float = 120.0) -> None:
    """A JPEG of the frames on screen at `times`, side by side; without a height they are sized to be looked at."""
    count = len(times)
    if frame_height is None:
        frame_height = 270 if width >= height else 420
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise ProductionRenderError("ffmpeg is not installed")
    fw = max(2, round(frame_height * width / height)) if width and height else frame_height
    g = _Graph(fw, frame_height, 24.0, 1)
    labels = []
    for t in times:
        idx, timing, _ = _source_frames(g, {"src_in": t, "hold": True, "media_duration": duration}, Path(path), 1)
        label = g.label("f")
        g.chains.append(f"[{idx}:v]{timing},scale={fw}:{frame_height}:flags=bicubic,setsar=1,format=yuvj444p[{label}]")
        labels.append(label)
    if count > 1:
        g.chains.append("".join(f"[{x}]" for x in labels) + f"hstack=inputs={count},format=yuvj420p[out]")
    else:
        g.chains.append(f"[{labels[0]}]format=yuvj420p[out]")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.stem}.{os.getpid()}.{time.monotonic_ns()}.jpg")
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    for inp in g.inputs:
        args += inp
    args += ["-filter_complex", ";".join(g.chains), "-map", "[out]", "-frames:v", "1", "-q:v", "4", str(tmp_out)]
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        proc.kill()
        await proc.wait()
        tmp_out.unlink(missing_ok=True)
        raise
    if proc.returncode != 0 or not tmp_out.is_file():
        tmp_out.unlink(missing_ok=True)
        tail = (stderr or b"")[-2000:].decode("utf-8", "replace").strip()
        raise ProductionRenderError(f"ffmpeg failed (exit {proc.returncode}): {tail}")
    os.replace(tmp_out, out_path)
