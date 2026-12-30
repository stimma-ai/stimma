"""Graphic elements: settings and their checks, the program API, hand edits, frames and export."""

import asyncio
import shutil
import subprocess

import numpy as np
import pytest
from PIL import Image

from productions import elements, frames
from productions.render import render_timeline
from productions.runner import ProductionProgramError, run_program

VOICE = {"line": {"kind": "audio", "takes": [{"id": "v1", "media_id": 9, "media_hash": "h9", "label": "voice", "marks": {},
                                             "duration": 4.0, "has_audio": True, "said": "Every stall has a story worth telling",
                                             "sound": {"lufs": -18, "from": 0.3, "to": 3.8}}]}}


def program(body, w=640, h=360):
    lines = "\n".join("    " + ln for ln in body.strip().splitlines())
    return f"@production(width={w}, height={h}, fps=24, background=\"#204060\")\ndef build(p):\n{lines}\n"


async def run(body, edits=None, **kw):
    return await run_program(program_source=program(body, **kw), slots=VOICE, edits=edits)


def items(tl):
    return {i["id"]: i for t in tl["tracks"] for i in t["items"]}


@pytest.fixture
def store(tmp_path):
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=2)
    frames.use_renderer(r)
    yield r
    frames.use_renderer(None)


def test_settings_have_defaults_and_say_what_is_wrong():
    el, _ = elements.element_of("arrow", {"start": (0.1, 0.2), "head": "circle"})
    assert el["end"] == [0.6, 0.4] and el["head"] == "circle" and el["width"] == 0.008
    with pytest.raises(elements.ElementError, match="arrow-solid"):
        elements.element_of("arrow", {"head": "spear"})
    with pytest.raises(elements.ElementError, match="it has: shape, box"):
        elements.element_of("shape", {"tint": "#fff"})
    with pytest.raises(elements.ElementError, match="x, y, width, height"):
        elements.element_of("callout", {"box": (0.1, 0.2)})
    el, warn = elements.element_of("shape", {"fill": "#FF0000"}, {"fill": "nope", "radius": 0.9})
    assert el["fill"] == "#FF0000" and el["radius"] == 0.9 and len(warn) == 1


def test_moving_and_growing_an_element_keeps_its_middle():
    el, _ = elements.element_of("shape", {"box": (0.1, 0.1, 0.2, 0.2)})
    moved = elements.placed(el, (0.5, 0.5), 2.0)
    assert moved["box"] == [0.3, 0.3, 0.4, 0.4]
    ar, _ = elements.element_of("arrow", {"start": (0.2, 0.2), "end": (0.4, 0.4)})
    assert elements.placed(ar, (0.5, 0.5))["start"] == [0.4, 0.4]


async def test_every_kind_from_the_program():
    tl = await run('''
a = p.card("a", dur=3)
p.shape("s", "star", box=(0.1, 0.1, 0.2, 0.3), fill={"gradient": "gold"}, glow=True, over=a)
p.arrow("ar", (0.2, 0.8), (0.6, 0.4), bend=0.3, over=a)
p.callout("c", "circle", box=(0.5, 0.5, 0.2, 0.2), over=a)
p.lower_third("lt", "Maya Okafor", "Head of Design", over=a, look="pill")
p.icon("i", "heart", box=(0.8, 0.1, 0.1, 0.15), color="#FF6B57", over=a)
p.counter("n", 0, 12500, prefix="$", place=(0.5, 0.3), over=a)
p.progress_bar("b", steps=5, value=0.4, over=a)
line = p.audio("vo", "line", at=0)
p.captions("cap", line, group=3)
''')
    it = items(tl)
    assert {i["kind"] for i in it.values() if i["id"] not in ("a", "vo")} == {"graphic"}
    assert it["s"]["element"]["shape"] == "star" and it["s"]["element"]["glow"]["color"] == "#FF3FD8"
    assert it["ar"]["motion"]["enter"]["kind"] == "draw"  # arrows draw themselves on
    assert it["lt"]["look"] == "pill" and it["lt"]["look_style"]["box"] and it["lt"]["font_size"] > 0
    assert it["n"]["motion"]["keys"]["progress"][-1][1] == 1.0 and it["n"]["element"]["at"] == [0.5, 0.3]
    assert it["cap"]["element"]["words"][:2] == ["Every", "stall"] and len(it["cap"]["element"]["times"]) == 7
    assert it["cap"]["start"] == 0.0 and it["cap"]["duration"] == pytest.approx(4.0)
    assert not tl["warnings"]
    with pytest.raises(ProductionProgramError, match="follow a voice line"):
        await run('a = p.card("a", dur=3)\np.captions("c", a)')


async def test_hand_edits_change_settings_place_and_size():
    body = 'a = p.card("a", dur=3)\np.shape("s", "rect", box=(0.1, 0.1, 0.2, 0.2), over=a)'
    edits = {"overrides": {"s": {"element": {"shape": "ellipse", "fill": "#00FF00"}, "position": [0.5, 0.5], "size": 2}}}
    s = items(await run(body, edits))["s"]
    assert s["element"]["shape"] == "ellipse" and s["element"]["fill"] == "#00FF00"
    assert s["element"]["box"] == [0.3, 0.3, 0.4, 0.4] and {"element", "position", "size"} <= set(s["edited"])


async def test_graphics_added_by_hand():
    edits = {"added": {"arrow-1": {"kind": "graphic", "type": "arrow", "over": "a", "settings": {"bend": 0.5}}}}
    tl = await run('a = p.card("a", dur=3)', edits)
    ar = items(tl)["arrow-1"]
    assert ar["kind"] == "graphic" and ar["element"]["bend"] == 0.5 and ar["start"] == 0.0 and ar["duration"] == 3.0
    bad = await run('a = p.card("a", dur=3)', {"added": {"x": {"kind": "graphic", "type": "arrow", "over": "a",
                                                               "settings": {"head": "spear"}}}})
    assert "x" not in items(bad) and any("spear" in w for w in bad["warnings"])


async def test_frames_follow_what_changes(store):
    tl = await run('''
a = p.card("a", dur=3)
p.shape("still", "rect", box=(0.1, 0.1, 0.2, 0.2), over=a)
p.counter("n", 0, 10, over=a)
line = p.audio("vo", "line", at=0)
p.captions("cap", line, group=2)
''')
    frames.plan_timeline(tl)
    it = items(tl)
    assert len(it["still"]["frames"]["full"]) == 1
    # Counting to 10 changes the picture at most 11 times; captions once per word.
    assert 2 <= len(set(it["n"]["frames"]["full"])) <= 11
    assert len(set(it["cap"]["frames"]["full"])) == 7


ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


@ffmpeg
async def test_elements_export_as_drawn(store, tmp_path):
    W, H = 640, 360
    tl = await run('''
a = p.card("a", dur=2, color="#204060")
p.shape("s", "rounded", box=(0.1, 0.2, 0.3, 0.3), fill="#FF0000", over=a)
p.arrow("ar", (0.5, 0.8), (0.9, 0.3), color="#00FF00", over=a)
''')
    out = tmp_path / "out.mp4"
    await render_timeline(tl, media_paths={}, out_path=out)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         check=True, capture_output=True).stdout
    n = W * H * 3
    got = [np.frombuffer(raw[i:i + n], np.uint8).reshape(H, W, 3).astype(float) for i in range(0, len(raw), n)]
    it = items(tl)
    bg = np.array([0x20, 0x40, 0x60], float)
    for k in (3, 10, 30):
        want = np.broadcast_to(bg, (H, W, 3)).copy()
        for item in (it["s"], it["ar"]):
            fr = item["frames"]
            key = fr["full"][frames._frame_at(fr, k / 24)]
            im = np.asarray(Image.open(store.store.path(key)).convert("RGBA")).astype(float)
            r = fr["rect"]
            a = im[..., 3:4] / 255
            sl = (slice(r["y"], r["y"] + r["h"]), slice(r["x"], r["x"] + r["w"]))
            want[sl] = im[..., :3] * a + want[sl] * (1 - a)
        luma = np.array([0.299, 0.587, 0.114])
        diff = np.abs(got[k] @ luma - want @ luma)
        assert diff.mean() < 1.5, (k, diff.mean())
    # The arrow drew itself on: shorter early than late.
    early = len(set(it["ar"]["frames"]["full"]))
    assert early > 5


DRAWING = '''import doodla as dd
@dd.program(size=(200, 100))
def bar(p, color: str = "#FF0000", t: float = 0.0):
    p.no_stroke()
    p.fill(color)
    p.rect(0, 0, 200 * min(1.0, 0.25 + t), 100)
'''


@ffmpeg
async def test_a_drawing_of_ones_own_is_drawn_at_its_rate(store, tmp_path):
    src = (f'a = p.card("a", dur=1)\n'
           f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), props={{"color": "#00FF00"}}, moving=True, rate=4, over=a)')
    tl = await run(src)
    d = items(tl)["d"]
    assert d["element"]["props"] == {"color": "#00FF00"} and d["element"]["rate"] == 4
    frames.plan_timeline(tl)
    fr = d["frames"]
    assert len(fr["full"]) == 4 and fr["at"] == [0.0, 0.25, 0.5, 0.75]
    store.wait(fr["full"], timeout=120)
    first = np.asarray(Image.open(store.store.path(fr["full"][0])).convert("RGBA"))
    last = np.asarray(Image.open(store.store.path(fr["full"][-1])).convert("RGBA"))
    # Green where it drew, and more of it as t goes on; nothing where it drew nothing.
    assert first[..., 1].max() > 200 and (last[..., 3] > 128).sum() > 2 * (first[..., 3] > 128).sum()
    with pytest.raises(ProductionProgramError, match="doodla program"):
        await run('a = p.card("a", dur=1)\np.drawing("d", "print(1)", over=a)')


@ffmpeg
async def test_frames_of_a_drawing_are_drawn_many_to_a_process(tmp_path, monkeypatch):
    """One sandboxed process draws a run of a drawing's frames (doodla's render_frames), the same pixels as alone."""
    from productions import graphics

    calls = []
    real = graphics._program_frames

    def counted(el, times, bw):
        calls.append(list(times))
        return real(el, times, bw)

    monkeypatch.setattr(graphics, "_program_frames", counted)
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=1)
    frames.use_renderer(r)
    try:
        src = (f'a = p.card("a", dur=2)\n'
               f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), moving=True, rate=12, over=a)')
        tl = await run(src)
        frames.plan_timeline(tl)
        full = items(tl)["d"]["frames"]["full"]
        assert len(full) == 24
        r.wait(full, timeout=120)
        assert len(calls) < 4 and max(len(c) for c in calls) > 12
        # A frame drawn with the others is the frame drawn alone.
        job = r._jobs[full[5]]
        alone = tmp_path / "alone.png"
        await asyncio.to_thread(graphics.draw_element, job.spec, job.lay, job.scale, alone, 640, 360)
        assert calls[-1] == [job.spec["anim"]["t"]]
        a = np.asarray(Image.open(alone).convert("RGBA")).astype(int)
        b = np.asarray(Image.open(r.store.path(full[5])).convert("RGBA")).astype(int)
        assert a.shape == b.shape and np.abs(a - b).max() <= 1
    finally:
        frames.use_renderer(None)


STATEFUL = '''import doodla as dd
seen = []
@dd.program(size=(100, 50))
def remembers(p, t: float = 0.0, marks: list = []):
    seen.append(t)
    marks.append(t)
    p.no_stroke()
    p.fill("#00FF00" if len(seen) == 1 and len(marks) == 1 else "#FF0000")
    p.rect(0, 0, 100, 50)
'''


def test_frames_drawn_together_do_not_share_what_the_program_keeps():
    """A program that keeps something between calls draws the same frame batched as alone."""
    from productions import graphics

    el = {"source": STATEFUL, "props": {"marks": []}}
    batched = graphics.program_frames(el, [0.0, 0.5, 1.0], 100)
    alone = graphics.program_frames(el, [0.5], 100)
    a, b = np.asarray(alone[0]), np.asarray(batched[1])
    assert tuple(a[25, 50]) == (0, 255, 0, 255)
    assert np.array_equal(a, b) and all(np.array_equal(np.asarray(f), a) for f in batched)


TALL = '''import doodla as dd
@dd.program(size=(100, 1000))
def tall(p, t: float = 0.0):
    p.no_stroke()
    p.fill("#3FA9F5")
    p.rect(0, 0, 100, 1000 * min(1.0, 0.2 + t))
'''


def test_a_batch_too_big_or_too_slow_is_drawn_again_in_halves(monkeypatch):
    """Batches are sized by the shape a drawing comes out in, not its box; one a process cannot return or
    finish is drawn again in halves, down to single frames."""
    from productions import graphics
    from scalable_image_worker import ScalableImageTimeoutError

    el = {"source": TALL, "props": {}, "box": [0.1, 0.1, 0.5, 0.1]}
    W, H = 1280, 720
    bw, _ = graphics._program_size(el, 1.0, W, H)
    graphics._shapes.pop(graphics._shape_key(el), None)
    guess = graphics.program_batch_limit(el, 1.0, W, H)  # from the box: far too many for a drawing 10x as tall
    calls = []
    real = graphics._program_frames

    def counted(el_, times, bw_):
        calls.append(len(times))
        return real(el_, times, bw_)

    monkeypatch.setattr(graphics, "_program_frames", counted)
    # 24 frames of 640x6400 are more than one process may return (256 MiB); each alone is fine.
    out = graphics.program_frames(el, [i / 24 for i in range(24)], bw)
    assert bw == 640 and [im.size for im in out] == [(640, 6400)] * 24 and calls == [24, 12, 12]
    # Once drawn, its own shape sizes its batches.
    assert graphics.program_batch_limit(el, 1.0, W, H) < guess
    # Too slow: halves, then single frames; only a single frame that is too slow fails.
    calls.clear()

    def slow(el_, times, bw_):
        calls.append(len(times))
        if len(times) > 1:
            raise ScalableImageTimeoutError("too slow", error_type="TimeoutError")
        return ["frame"]

    monkeypatch.setattr(graphics, "_program_frames", slow)
    assert graphics.program_frames(el, [0.0, 0.1, 0.2, 0.3], bw) == ["frame"] * 4
    assert calls == [4, 2, 1, 1, 2, 1, 1]


async def test_a_drawings_frames_go_together_from_the_playhead(tmp_path):
    """Frames from the playhead on go in long runs; the frame a scrub asks for is drawn alone, at once, even
    when a run already took it."""
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=1)
    r._start = lambda: None  # nothing draws: the test takes the jobs itself
    src = (f'a = p.card("a", dur=2)\n'
           f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), moving=True, rate=12, over=a)')
    tl = await run(src)
    jobs = [j for j in frames.plan_item(items(tl)["d"], 640, 360) if not j.low]
    n = len({j.key for j in jobs})

    def take():
        with r._lock:
            job = r._next()
            r._running.add(job.key)
            return [job, *r._companions(job, r._picked[0] in (-2, -1))]

    token = r.register(jobs)
    r.focus(token, 0.0)
    run_ = take()
    assert [round(j.spans[0][0], 3) for j in run_[:3]] == [0.0, 0.083, 0.167] and len(run_) == n
    assert all(j.batch == run_[0].batch for j in run_)
    # A scrub to a frame that run took: it is drawn on its own, first.
    r.focus(token, 1.0, exact=True)
    alone = take()
    assert [round(j.spans[0][0], 3) for j in alone] == [1.0]


async def test_a_frame_that_fails_alone_fails_alone_and_the_rest_show_as_they_come(tmp_path, monkeypatch):
    """A batch split down to a frame that cannot be drawn: every other frame is written as soon as its own
    process is back, and only that frame is reported as failed."""
    from productions import graphics
    from scalable_image_worker import ScalableImageTimeoutError

    src = (f'a = p.card("a", dur=2)\n'
           f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), moving=True, rate=4, over=a)')
    tl = await run(src)
    jobs = [j for j in frames.plan_item(items(tl)["d"], 640, 360) if not j.low]
    ts = [j.spec["anim"]["t"] for j in jobs]
    assert ts == [0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75]
    events = []

    def fake(el, times, bw):
        events.append(("draw", list(times)))
        if len(times) > 1 or times == [0.5]:
            raise ScalableImageTimeoutError("too slow", error_type="TimeoutError")
        return [Image.new("RGBA", (bw, bw // 2), (0, 255, 0, 255))]

    monkeypatch.setattr(graphics, "_program_frames", fake)
    paths = [tmp_path / f"{n}.png" for n in range(len(jobs))]

    def published(i, err):
        events.append(("published", ts[i], None if err is None else err.error_type, paths[i].is_file()))

    await asyncio.to_thread(graphics.draw_program_frames, [(j.spec, j.lay, j.scale, p) for j, p in zip(jobs, paths)],
                            640, 360, published)
    done = [e for e in events if e[0] == "published"]
    assert sorted(e[1] for e in done) == ts
    assert [e[1] for e in done if e[2]] == [0.5]  # only the frame that failed alone
    assert all(e[3] for e in done if not e[2])
    # The first frame was out before the second half was even started.
    first = events.index(("published", 0.0, None, True))
    assert first < events.index(("draw", ts[4:]))


async def test_a_second_scrub_sends_the_first_ones_frame_back_to_its_batch(tmp_path):
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=1)
    r._start = lambda: None
    src = (f'a = p.card("a", dur=2)\n'
           f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), moving=True, rate=12, over=a)')
    tl = await run(src)
    jobs = [j for j in frames.plan_item(items(tl)["d"], 640, 360) if not j.low]
    token = r.register(jobs)
    r.focus(token, 0.0)
    with r._lock:
        job = r._next()
        r._running.add(job.key)
        r._companions(job, False)  # one batch takes them all
    at = {round(j.spans[0][0], 3): j.key for j in jobs}
    r.focus(token, 1.0, exact=True)
    r.focus(token, 1.5, exact=True)
    with r._lock:
        picked = r._next()
    assert picked.key == at[1.5]
    assert at[1.0] not in r._prio and at[1.0] in r._claimed  # back with its batch, which still draws it


async def test_a_scrubbed_frame_stays_first_while_the_playhead_stays_on_it(tmp_path):
    """Every thread busy when the scrub comes: the editor's next polls at the same frame keep it first."""
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=1)
    r._start = lambda: None
    src = (f'a = p.card("a", dur=2)\n'
           f'p.drawing("d", {DRAWING!r}, box=(0.1, 0.1, 0.4, 0.2), moving=True, rate=12, over=a)')
    tl = await run(src)
    jobs = [j for j in frames.plan_item(items(tl)["d"], 640, 360) if not j.low]
    token = r.register(jobs)
    r.focus(token, 0.0)
    with r._lock:
        job = r._next()
        r._running.add(job.key)
        r._companions(job, False)  # the one thread is busy with a batch of them all
    at = {round(j.spans[0][0], 3): j.key for j in jobs}
    r.focus(token, 1.0, exact=True)
    r.focus(token, 1.0)  # the polls that follow, the playhead still there
    r.focus(token, 1.04)
    with r._lock:
        assert r._next().key == at[1.0]


def test_a_frame_one_attempt_drew_is_not_reported_failed(tmp_path):
    r = frames.Renderer(frames.Store(tmp_path / "frames"), workers=1)
    job = frames.Job("0" * 32, {"kind": "text"}, {"rect": {}}, 1.0, False, [(0.0, 1.0)])
    r._jobs[job.key] = job
    r._published(job, "TimeoutError: too slow", 0.0)  # the batch failed on it
    assert job.key in r._failed
    r.store.path(job.key).parent.mkdir(parents=True, exist_ok=True)
    r.store.path(job.key).write_bytes(b"png")
    r._published(job, None, 0.0)  # drawn alone for a scrub
    assert job.key not in r._failed
    r._published(job, "TimeoutError: too slow", 0.0)  # or the batch fails after it was drawn
    assert job.key not in r._failed
    # Failed, then drawn by another attempt whose word is not in yet: status says ready, not failed.
    token = r.register([job])
    r._failed[job.key] = "TimeoutError: too slow"
    st = r.status(token)
    assert st["ready"] == [job.key] and st["failed"] == []


async def test_captions_go_with_their_voice_when_shots_move():
    slots = dict(VOICE)
    body = '''
a = p.card("a", dur=3)
b = p.card("b", dur=5)
line = p.audio("vo", "line", at=b.start)
p.captions("cap", line)
'''
    for edits in ({"order": ["b", "a"]}, {"overrides": {"a": {"dur_delta": -1.5}}}, {"overrides": {"vo": {"shift": 0.5}}},
                  {"overrides": {"a": {"hidden": True}}}):
        it = items(await run_program(program_source=program(body), slots=slots, edits=edits))
        assert (it["cap"]["start"], it["cap"]["duration"]) == (it["vo"]["start"], it["vo"]["duration"]), edits


HEARD = [["Every", 0.42, 0.7], ["stall", 0.7, 1.2], ["has", 2.0, 2.2], ["a", 2.2, 2.3], ["story", 2.3, 2.9],
         ["worth", 3.0, 3.3], ["telling", 3.3, 3.8]]


def heard_in(said=True):
    take = {**VOICE["line"]["takes"][0], "words": HEARD}
    if not said:
        take.pop("said")
    return {"line": {"kind": "audio", "takes": [take]}}


async def test_captions_use_the_times_words_were_heard_at():
    body = 'a = p.card("a", dur=6)\nline = p.audio("vo", "line", at=1.0)\np.captions("cap", line)'
    for slots in (heard_in(), heard_in(said=False)):  # made from words, and recorded
        el = items(await run_program(program_source=program(body), slots=slots))["cap"]["element"]
        assert el["words"] == [w for w, _, _ in HEARD] and el["times"] == [t for _, t, _ in HEARD]
        # The start of the voice cut off: its first words are not shown, and the rest stay with the sound.
        el = items(await run_program(program_source=program(body), slots=slots, edits={"overrides": {"vo": {"in_delta": 1.5}}}))["cap"]["element"]
        assert el["words"] == ["has", "a", "story", "worth", "telling"]
        assert el["times"] == pytest.approx([0.5, 0.7, 0.8, 1.5, 1.8])
        # Only a pause is left of it: no captions, and nothing breaks.
        tl = await run_program(program_source=program(body), slots=slots, edits={"overrides": {"vo": {"in_delta": 1.3, "out_delta": -2.1}}})
        assert items(tl)["cap"]["element"]["words"] == []
        frames.plan_timeline(tl)


async def test_captions_of_a_video_from_before_words_were_heard_stay_as_they_were():
    body = 'a = p.card("a", dur=6)\nline = p.audio("vo", "line", at=1.0)\np.captions("cap", line)'
    el = items(await run_program(program_source=program(body), slots=VOICE))["cap"]["element"]
    assert el["times"] == [0.3, 0.8482, 1.3964, 1.7759, 1.9867, 2.5349, 3.0831]


async def test_a_line_whose_words_are_not_known_never_stops_the_video():
    recorded = heard_in(said=False)["line"]["takes"][0]
    unheard = {**{k: v for k, v in recorded.items() if k != "words"}, "id": "t2", "media_id": 77}
    slots = {"line": {"kind": "audio", "takes": [recorded, unheard]}}
    body = '''
a = p.card("a", dur=6)
line = p.audio("vo", "line", at=1.0)
cap = p.captions("cap", line, enter="fade")
p.move(cap, opacity=[(0, 0), (1, 1)])
p.text("t", "Every bowl has a story worth telling", at=1.0, dur=4, enter={"kind": "words", "follow": line})
p.text("story", "A story", at=next(t for w, t, _ in p.word_times(line) if w == "story"), dur=1)
'''
    known = await run_program(program_source=program(body), slots=slots)
    assert "unheard" not in known and items(known)["cap"]["element"]["words"]
    # Another take of the line, which nobody has listened to yet.
    tl = await run_program(program_source=program(body), slots=slots, edits={"takes": {"line": "t2"}, "overrides": {"cap": {"position": [0.5, 0.2]}}})
    got = items(tl)
    assert got["cap"]["element"]["words"] == [] and got["cap"]["placed"] == [0.5, 0.2]
    assert tl["unheard"] == [77]
    assert tl["warnings"] == ["the words of 'vo' are not known, so its captions are left out",
                              "the words of 'vo' are not known, so when each is said is a guess"]
    assert 1.0 < got["story"]["start"] < 5.0 and len(got["t"]["motion"]["times"]) == 7
    frames.plan_timeline(tl)
    # And with its words.
    slots["line"]["takes"][1] = {**unheard, "words": HEARD}
    tl = await run_program(program_source=program(body), slots=slots, edits={"takes": {"line": "t2"}})
    assert "unheard" not in tl and items(tl)["cap"]["element"]["words"] == [w for w, _, _ in HEARD]


async def test_words_of_a_sound_nobody_was_heard_in():
    slots = heard_in(said=False)
    slots["line"]["takes"][0].pop("words")
    body = 'a = p.card("a", dur=6)\nline = p.audio("vo", "line", at=0)\n'
    tl = await run_program(program_source=program(body + 'p.captions("c", line)\np.text("t", "Hi there", at=0, dur=2, enter={"kind": "words", "follow": line})'), slots=slots)
    assert items(tl)["c"]["element"]["words"] == [] and tl["unheard"] == [slots["line"]["takes"][0]["media_id"]]
    frames.plan_timeline(tl)
    # Nor does a program that looks for one of its words.
    tl = await run_program(program_source=program(body + 'p.text("t", "Hi", at=next((t for w, t, _ in p.word_times(line) if w == "hi"), 2.0), dur=1)'), slots=slots)
    assert items(tl)["t"]["start"] == 2.0 and tl["unheard"] and "are not known" in tl["warnings"][0]


async def test_graphics_wipe_and_reveal_like_words(store):
    tl = await run('''
a = p.card("a", dur=2)
p.template("who", "lower_third", over=a, name="Maya Okafor", role="Head of Design")
p.shape("bar", "rect", box=(0.1, 0.1, 0.5, 0.1), over=a, enter="wipe")
p.counter("n", 5, 5, over=a, enter="words")
''')
    frames.plan_timeline(tl)
    it = items(tl)
    for id in ("who-bar", "bar"):
        fr = it[id]["frames"]
        assert len(set(fr["full"])) > 5, id  # it comes out over frames
        store.wait([fr["full"][1], fr["full"][-1]], timeout=60)
        early = np.asarray(Image.open(store.store.path(fr["full"][1])).convert("RGBA"))[..., 3]
        late = np.asarray(Image.open(store.store.path(fr["full"][-1])).convert("RGBA"))[..., 3]
        assert (early > 128).sum() < 0.5 * (late > 128).sum(), id


async def test_a_counter_counts_whatever_else_moves_it():
    body = 'a = p.card("a", dur=3)\np.counter("n", 0, 100, over=a, enter="pop")'
    for edits in (None, {"overrides": {"n": {"motion": {"enter": {"kind": "fade"}}}}},
                  {"overrides": {"n": {"motion": {"keys": {"rotation": [[0, 5, "linear"]]}}}}}):
        m = items(await run(body, edits))["n"]["motion"]
        assert m["keys"]["progress"][0][1] == 0.0 and m["keys"]["progress"][-1][1] == 1.0, edits


def test_logos_keep_their_groups_places_and_colors():
    from productions import graphics

    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
           '<g transform="translate(50 0)" fill="#00FF00"><rect x="0" y="0" width="50" height="50"/>'
           '<g transform="scale(0.5)" style="fill:#0000FF"><rect x="0" y="100" width="100" height="100"/></g></g></svg>')
    box, paths = graphics._svg_paths(svg)
    assert box == [0.0, 0.0, 100.0, 100.0] and [p[1] for p in paths] == ["#00FF00", "#0000FF"]
    assert paths[0][4] == [1.0, 0.0, 0.0, 1.0, 50.0, 0.0] and paths[1][4] == [0.5, 0.0, 0.0, 0.5, 50.0, 0.0]


async def test_a_logo_is_drawn_where_its_groups_put_it(store):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
           '<g transform="translate(50 0)" fill="#00FF00"><rect x="0" y="0" width="50" height="50"/></g></svg>')
    tl = await run(f'a = p.card("a", dur=1)\np.icon("logo", svg={svg!r}, box=(0.0, 0.0, 0.5, 0.5 * 640 / 360), over=a)')
    frames.plan_timeline(tl)
    fr = items(tl)["logo"]["frames"]
    store.wait(fr["full"], timeout=60)
    im = np.asarray(Image.open(store.store.path(fr["full"][0])).convert("RGBA")).astype(int)
    r = fr["rect"]
    # The logo fills 320x320 at the top left of the frame; its square is the top right quarter of that, green.
    at = lambda x, y: im[y - r["y"], x - r["x"]]
    assert at(240, 80)[1] > 200 and at(240, 80)[0] < 60 and at(80, 80)[3] < 20
