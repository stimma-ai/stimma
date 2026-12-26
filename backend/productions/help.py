"""What the agent reads about building a video from clips with a small program.

This text is product surface: the agent inside the app learns the feature from
it. It speaks of "a video you build from clips with a small program", never of
the internal names.
"""

from __future__ import annotations

OVERVIEW = '''\
stimma.video: build one video from several clips with a small program

Use it for any video made of more than one clip, or with titles, captions or
music. A single clip from a video tool needs none of this.

How it works: you generate the clips with the video tools, then write a short
Python program that places them on a timeline: which clip plays when, which
part of it, how one shot passes to the next, the words on screen, the sound.
The program renders nothing itself. Running it gives a timeline; saving
renders that timeline to an ordinary mp4 and keeps the program and every clip
with it. The person then sees the video in the chat's side panel, plays it,
picks a different take for a shot, trims shots, turns the program's knobs and
refers to a shot in their next message.

Steps
  1. Generate the clips with the video tools (run several in parallel, in the
     background when they take minutes). When the person asks for options,
     make several candidates ("takes") for a shot; each becomes a choice they
     can switch between by hand.
  2. Write the program to a workspace file with write_file, e.g. video.py.
  3. print(await stimma.video.check("video.py", slots={...})) runs it and
     shows the timeline: length, each item's id, start, length and take, the
     knobs, warnings. Fix and check again until it reads right. Nothing is
     rendered.
  4. r = await stimma.video.save("video.py", slots={...}, title="Night market")
     renders and saves it. Printing r shows the timeline again.
  5. stimma.show(r, role="final", artifact=True, title="Night market") shows
     it the first time.
     For every later version: stimma.show(r, role="final", revises=<asset id>,
     revision_note="what changed").

Slots and takes
  A slot is a named place for the clips one shot can use. Its takes are
  alternatives for the same moment: any of them could play there. A clip that
  shows something else belongs to another shot, so give it a slot of its own. slots= maps a slot
  name to a list of takes; a take is a tool result, a media id, or
  {"media": <result or id>, "label": "Wide", "marks": {"door": 2.4}}.
  In each slot the takes get ids t1, t2, ... in the order given, and an id
  never changes. The first take plays unless the person picked another;
  choose={"stalls": 1} (an index into the slot's takes) or
  choose={"stalls": "t3"} picks one yourself. Sound files (music, voice) are
  takes too; use them with p.audio. Stills are takes that need dur=.

Changing a saved video
  Always pass base=<asset id> when you change a video you already showed:
      r = await stimma.video.save("video.py", base=42)
      stimma.show(r, role="final", revises=42, revision_note="Slower ending")
  With base=, the slots, takes and the person's hand changes (saved and
  unsaved) carry over by themselves; you pass only what is new. If the program
  file is gone, info = await stimma.video.fetch(asset_id=42) writes it back
  into the workspace and returns the slots with their take ids and lengths,
  the saved hand changes ("edits"), the unsaved ones ("draft") and the
  timeline.

More takes for a shot
  r = await stimma.video.save("video.py", base=42, slots={"stalls": [new1, new2]})
  appends the new takes to that slot (t3, t4, ...) and keeps the old ones, so
  the person can compare them. To swap a slot's takes out entirely, pass
  {"stalls": {"replace": [new1]}}.

What the person can change by hand
  In the side panel the person can pick a take for a shot, trim either end of
  a shot, change its length, speed, transition, volume or mute it, hold its
  last frame longer, fit or fill the picture and zoom or move it, change the
  words, size, place and fade of a text item, change the fades of a sound,
  remove a shot, reorder the shots, and turn the knobs your program declares.
  Those changes are tied to item ids, so keep every item's id the same when
  you rewrite the program, and the person's changes stay on it. They are kept
  automatically when you save again with base=. If an id disappears, its
  changes cannot apply; save reports them as hand edits that no longer match,
  so keep the old id or tell the person.
  When check or save reports shots removed or reordered by hand, leave them
  that way: do not put a shot back or re-sort the program unless asked.

When the person refers to a shot
  Their message starts with a "Referring to:" block, one line per part of a
  video they picked, like:
      Video item · **Stalls (0:02-0:06)** — in "Night market" `video-item:stalls`
  The text after video-item: is that item's id in your program (a shot, a
  card, a text or a sound); the name in quotes is the video's title, and the
  video they have open is the artifact in your context. Change that item in
  the program, then save with base= and show with revises=.

Call stimma.video.help("program") for everything a program can do,
stimma.video.help("example") for a complete worked example.'''

PROGRAM = '''\
The program

One .py file. It may import nothing except math. Two names are provided:
production (the decorator) and FULL (the whole frame, for crop=). Decorate one
build function; it receives p.

  @production(width=1280, height=720, fps=24, background="#000000")
  def build(p):
      ...

Times are in seconds. Every item has an id, unique in the program; keep it
stable across rewrites, because the person's hand changes are tied to it. Each
item call returns an item with .id, .start, .duration and .end.

Knobs (the person can turn these; the value is their setting, else the default)
  Name a knob so that turning it up gives more of what its name says (a
  "Length" knob makes the video longer, not shorter), and give it a step that
  suits its range.
  p.number(name, default, *, min, max, step=0.05, label=None) -> float
  p.toggle(name, default, *, label=None) -> bool
  p.choice(name, default, *, options, label=None) -> value
      options is a list of (value, label)
  p.subset(name, default, *, options, label=None) -> list
      an ordered choice of several options

Facts about the clips
  p.take(slot) -> the slot's chosen take: .id, .kind ("clip", "still" or
      "audio"), .duration (None for a still), .width, .height, .fps,
      .has_audio, .marks (name -> seconds) and .mark(name)
  p.now   where the main track currently ends
  p.last  the last item on the main track
  p.fit(crop, take, area, max_scale=None) / p.fill(crop, take, area)
      a box in output pixels: the cropped picture fitted inside, or covering,
      area ({"x", "y", "w", "h"})

The main track (one item after another)
  p.shot(id, slot, *, src=None, dur=None, hold=False, crop=None, box=None,
         fit="fill", transition=None, volume_db=0.0, mute=False, label=None)
      src=(a, b) is the part of the take to use (default: all of it).
      dur retimes that part to this length (default: its own length).
      hold=True shows the frame at src[0] for dur. A still needs dur.
      crop is a rect in fractions of the source frame (default FULL). box is
      the area for the picture in output pixels (default: the whole frame).
      The picture always keeps its shape: fit="fill" covers the area and cuts
      off what falls outside it, fit="fit" fits it inside the area.
      transition into this shot: ("cut", 0), ("dissolve", seconds),
      ("wipe", seconds) or ("dip", seconds, "#000000"). Dissolve and wipe
      overlap this shot with the one before by their length; a dip fades the
      one before out to the color and this one back in from it, half the
      length each, so it does not change the video's length.
      Times snap to whole frames.
  p.card(id, *, dur, color="#000000", transition=None, label=None)
      a solid color on the main track

Above the main track
  p.layer(id, slot, *, over, src=None, dur=None, hold=False, crop=None,
          box=None, fit="fit", opacity=1.0, label=None)
      a second picture for exactly as long as over (an item or a list of
      items) runs, e.g. picture in picture. The clip plays at normal speed and
      holds its last frame if it is shorter; dur= retimes it to that length.
      box is its area; the picture fits inside it (or fills it with
      fit="fill").
  p.text(id, text, *, over=None, at=None, dur=None, style="caption", size=None,
         color="#FFFFFF", align="center", position=None, font=None, fade=None,
         label=None)
      words above everything, for as long as over runs, or from at for dur.
      style: "title" (large, centered), "caption" (lower third), "label" (small,
      upper left). position=(x, y) puts the text's center at fractions of the
      frame. Text over items fades in and out with their dissolves and dips;
      fade=seconds sets its fade in and out instead.

Sound
  p.audio(id, slot, *, at, src=None, gain_db=0.0, fade_in=0.0, fade_out=0.0,
          envelope=(), label=None)
      a stretch of sound starting at at. envelope is a list of
      (time on the timeline, change in dB) points, linear between them, e.g.
      to duck music under a voice. Clips keep their own sound; set volume_db or
      mute=True on a shot to change it.

Errors (an unknown slot, a repeated id, a shot with less than a frame of
media, any Python error) stop the run; check and save report the message and
the program line.'''

EXAMPLE = '''\
A complete example

Generate the clips (several takes for "stalls" because the person asked for
options), write the program, check it, save it, show it.

  # video.py
  @production(width=1280, height=720, fps=24, background="#000000")
  def build(p):
      length = p.number("length", 1.0, min=0.6, max=1.6, step=0.1, label="Length")
      music_on = p.toggle("music", True, label="Music")

      p.card("title-card", dur=2.0 * length, color="#0B0D11")
      p.text("title", "Night market", over=p.last, style="title")

      a = p.shot("arrive", "arrive")
      b = p.shot("stalls", "stalls", src=(0.5, 4.0), transition=("dissolve", 0.4))
      p.text("cap-stalls", "Every stall has a story", over=b, style="caption")
      c = p.shot("lantern", "lantern", dur=3.0 * length,
                 transition=("dip", 0.5, "#000000"))

      if music_on:
          p.audio("music", "music", at=0, src=(0, p.now), gain_db=-8,
                  fade_in=0.5, fade_out=1.5)

  # run_code
  slots = {
      "arrive": [arrive_clip],
      "stalls": [stalls_a, stalls_b, stalls_c],
      "lantern": [lantern_clip],
      "music": [{"media": music_track, "label": "Warm synth"}],
  }
  print(await stimma.video.check("video.py", slots=slots))
  r = await stimma.video.save("video.py", slots=slots, title="Night market")
  print(r)
  stimma.show(r, role="final", artifact=True, title="Night market")

Later, "make the lantern shot longer" (the video is asset 42): change dur= on
"lantern" in video.py, then

  r = await stimma.video.save("video.py", base=42)
  stimma.show(r, role="final", revises=42, revision_note="Longer lantern shot")'''

_TOPICS = {
    "program": PROGRAM, "api": PROGRAM, "reference": PROGRAM,
    "example": EXAMPLE, "examples": EXAMPLE,
}


def video_help(topic: str | None = None) -> str:
    if topic is None or not str(topic).strip():
        return OVERVIEW
    key = str(topic).strip().lower()
    if key in _TOPICS:
        return _TOPICS[key]
    if key in ("all", "everything"):
        return "\n\n".join((OVERVIEW, PROGRAM, EXAMPLE))
    return f'Unknown topic {topic!r}. Topics: "program", "example" (or no topic for the overview).'


# ---------------------------------------------------------------------------
# What the agent is told, only while the switch is on
# ---------------------------------------------------------------------------

REMINDER = (
    "<system-reminder>\n"
    "Videos made of more than one clip, or with titles, captions or music, are built with "
    "stimma.video inside run_code, like the rest of the stimma SDK: generate the clips with the "
    "video tools, write a small program that places them on a timeline, then "
    "stimma.video.check / .save and stimma.show. Before the first one, call run_code with "
    "print(stimma.video.help()) and follow it; do not join the clips into one file yourself. "
    "The person can change such a video by hand afterwards; save the next version with "
    "base=<asset id>.\n"
    "</system-reminder>"
)

QUICK_REF_LINE = (
    "\n  Videos from several clips: write video.py (@production), then await stimma.video.check('video.py', slots={...}) / "
    ".save('video.py', slots={...}, base=asset_id) / .fetch(asset_id=...); stimma.video.help(topic) (sync)."
)

_METHODS = {
    "video.check": (
        "await stimma.video.check(file, *, slots=None, base=None, choose=None) -> dict",
        "Run a video program and summarize its timeline. Renders nothing.",
    ),
    "video.save": (
        "await stimma.video.save(file, *, slots=None, base=None, choose=None, title=None, tags=None) -> VideoResult",
        "Run, render and save a video built from clips; show it with stimma.show(r, role='final', artifact=True | revises=id).",
    ),
    "video.fetch": (
        "await stimma.video.fetch(*, asset_id, dest=None) -> dict",
        "Write a saved video's program back into the workspace; returns slots, takes, edits, draft and timeline.",
    ),
    "video.help": (
        "stimma.video.help(topic=None) -> str",
        "How to build a video from clips with a program; topics 'program' and 'example'.",
    ),
}


async def video_reminder(session, chat=None) -> str:
    """The context reminder about stimma.video, or "" while the switch is off (and in flow chats)."""
    from productions.switch import productions_enabled

    if getattr(chat, "flow_id", None) is not None:
        return ""
    try:
        return REMINDER if await productions_enabled(session) else ""
    except Exception:
        return ""


def gate_sdk_help(quick_ref, method_help, overview):
    """Wrap the SDK help functions so they mention stimma.video only while the switch is on.

    Off, each wrapper returns exactly what the wrapped function returns.
    """
    from functools import wraps

    from productions.switch import productions_enabled_cached

    @wraps(quick_ref)
    def get_sdk_quick_ref() -> str:
        text = quick_ref()
        if not productions_enabled_cached():
            return text
        marker = "\n  Library:"
        return text.replace(marker, QUICK_REF_LINE + marker, 1) if marker in text else text + QUICK_REF_LINE

    @wraps(method_help)
    def get_sdk_method_help(name: str) -> str:
        if productions_enabled_cached():
            key = str(name or "").strip().lower()
            if key in _METHODS:
                signature, summary = _METHODS[key]
                return f"{signature}\n\n{summary}\n\n{video_help('program' if key == 'video.check' else None)}"
            if key in ("video", "stimma.video"):
                lines = ["Video methods:", ""]
                for signature, summary in _METHODS.values():
                    lines.append(f"  {signature}")
                    lines.append(f"    {summary}")
                return "\n".join(lines)
        return method_help(name)

    @wraps(overview)
    def get_sdk_overview() -> str:
        text = overview()
        if not productions_enabled_cached():
            return text
        marker = "\n  Library - "
        line = "\n  Video - check, save, fetch, help for videos built from clips with a program"
        return text.replace(marker, line + marker, 1) if marker in text else text + line

    return get_sdk_quick_ref, get_sdk_method_help, get_sdk_overview
