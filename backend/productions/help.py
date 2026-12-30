"""What the agent reads about building a video from clips with a small program.

This text is product surface: the agent inside the app learns the feature from
it. It speaks of "a video you build from clips with a small program", never of
the internal names.
"""

from __future__ import annotations

_TOPIC_LIST = (
    'print(stimma.video.help("music")) for one topic. Choose from tools, overview, look, montage, '
    'slots, shot, music, text, motion, graphics, templates, knobs, revisions, example, program or all.'
)

FIRST_CUT = '''\
Build an editable video in run_code.

Find candidates in one call with await stimma.library.inventory(["market", "gate"]).
Keep the shot list before generating. Python variables reset between calls.
  stimma.state["shots"] = [{"slot": "gate", "source": 10, "line": "We're in!"}]
Generate independent shots together. Keep the results with their sources.
  shots = stimma.state["shots"]
  for shot, clip in zip(shots, clips):
      shot["media_id"] = clip.media_id
  stimma.state["shots"] = shots
Keep trims and rejections there too. For earlier output use await stimma.recall().
Review once with print(await stimma.video.look(clips)) and view_image.
For talking clips with music, stimma.video.help("montage") shows how to build the
first cut straight from your saved shots in one run_code call.
As soon as you have a usable cut, show it. Tell the person about missing shots
or rough edges and refine them as a revision. Follow any requested review order.

Write video.py in the workspace, using stable ids and one slot per shot.
  @production(width=1280, height=720, fps=24)
  def build(p):
      a = p.shot("gate", "gate")
      b = p.shot("crowd", "crowd", src=(0.2, 1.8))
      p.music("bed", "song", quiet_over=[a, b])

The music repeats with crossfades, aligned to measured beats when available.
For a 16-beat phrase use loop_beats=16 in p.music and any p.beats calls.
Omit p.music and its slot if there's no music.

In run_code, give each slot its alternatives (media ids, tool results or
workspace paths). Use check for timing and warnings. Save renders the cut.
  slots = {"gate": [21], "crowd": [22, 23], "song": [24]}
  print(await stimma.video.check("video.py", slots=slots))
  r = await stimma.video.save("video.py", slots=slots, title="Night market")
  stimma.show(r, role="final", artifact=True, title="Night market")

For edits, fetch the current program with await stimma.video.fetch(asset_id=42),
keep item ids, save with base=42 and only new takes, then
  stimma.show(r, role="final", revises=42, revision_note="New ending")

''' + _TOPIC_LIST

_WORKFLOW = '''\
stimma.video: build one video from several clips with a small program

Use it for any video made of more than one clip, or with titles, captions,
music or a voiceover. A single clip from a video tool needs none of this until
something is added to it or changed.

How it works: you generate the clips with the video tools, then write a short
Python program that places them on a timeline: which clip plays when, which
part of it, how one shot passes to the next, the words on screen, the sound.
The program renders nothing itself. Running it gives a timeline; saving
renders that timeline to an ordinary mp4 and keeps the program and every clip
with it. The person then sees the video in the chat's side panel, plays it,
picks a different take for a shot, trims shots, turns the program's knobs and
refers to a shot in their next message.

Get to a first version fast. Do not work out the timing beforehand: write the
program, let check say how it falls, and adjust once. The person would rather
see a rough cut in two minutes than wait for a careful one.

Making a plan takes a minute, not ten, for a long video too: write the list of
shots with their lines, then start all the clips. The rest is fitted together
afterwards by the program; how, is all in this guide, so do not look into the
SDK or its files for more. A word of what you are making, before the first long
step, tells the person that it has begun.
  - Length: a narrator says about two and a half words a second. A narrated
    video of N seconds with a title and an end screen has room for about 1.8 x N
    words (30 s: some 55 words in all).
  - Clips: ask for each clip a second longer than what is said over it takes
    (words / 2.5 + 1), so nothing has to be stretched.
  - Music comes from the music and sound effects tool, whatever its name says:
    describe an instrumental, 20 to 30 seconds. p.music repeats it, so one is enough.
  - Prompts, voice and captions: write them once and go. Everything can be
    remade later, one piece at a time.

Steps
  1. Generate the clips with the video tools (run several in parallel, in the
     background when they take minutes). When the person asks for options,
     make several candidates ("takes") for a shot; each becomes a choice they
     can switch between by hand.
     Then print(await stimma.video.look(clip1, clip2, voice1, ...)) once with
     all of them: each one's length and size, how loud it is, when its sound
     is heard, and frames of every clip for view_image.
  2. Write the program to a workspace file with write_file, e.g. video.py.
  3. print(await stimma.video.check("video.py", slots={...})) runs it and
     shows the timeline: length, each item's id, start, length and take, the
     knobs, warnings. Fix issues that block the first cut. Nothing is rendered.
  4. r = await stimma.video.save("video.py", slots={...}, title="Night market")
     renders and saves it. Printing r shows the timeline again.
     To see how a clip or the saved video looks, print(await
     stimma.video.frames(r)) and view_image the path it prints (times=[1.5, 4]
     picks the moments).
     Everything you need to know about clips, levels and the result comes from
     look, check, save and frames. Do not run ffprobe or ffmpeg in a shell for
     it: that stops the person with a question, and takes longer.
     What is said in a clip, and when: await stimma.transcript(<media id or
     path>) gives every word with its start and end in seconds of the file. Do
     not cut on a word whose time_sure is False. Never start a speech recognizer
     or another model on their computer for it. You cannot hear how something
     sounds, so tell the person what to listen for.
  5. stimma.show(r, role="final", artifact=True, title="Night market") shows
     it the first time.
     For every later version: stimma.show(r, role="final", revises=<asset id>,
     revision_note="what changed").'''

_SLOTS = '''\
Slots and takes
  A slot is a named place for the clips one shot can use. Its takes are
  alternatives for the same moment: any of them could play there. A clip that
  shows something else belongs to another shot, so give it a slot of its own. slots= maps a slot
  name to a list of takes; a take is a tool result, a media id, the path of a
  workspace file (a sound you trimmed, say), or
  {"media": <any of those>, "label": "Wide", "marks": {"door": 2.4}}. Never put
  the pieces in the library with stimma.library.save: the video keeps them
  itself, and the person's library is for finished things.
  When you offered several candidates for a shot, put them all in its slot, not
  only the one that was picked: choose= picks it, and the person can still
  switch. Give every clip and take a label of a few words that says what is in it.
  In each slot the takes get ids t1, t2, ... in the order given, and an id
  never changes. The first take plays unless the person picked another;
  choose={"stalls": 1} (an index into the slot's takes) or
  choose={"stalls": "t3"} picks one yourself. Sound files (music, voice) are
  takes too; use them with p.audio. Stills are takes that need dur=.'''

_REVISIONS = '''\
Changing a saved video
  Always pass base=<asset id> when you change a video you already showed:
      r = await stimma.video.save("video.py", base=42)
      stimma.show(r, role="final", revises=42, revision_note="Slower ending")
  Another cut that should stand beside the original (a shorter one, one for
  another channel) is a video of its own: save it with base=42 all the same, then
  stimma.show(r, role="final", artifact=True, title="Night market, 8 s"). Asset 42
  stays as it is.
  With base=, the slots, takes and the person's hand changes (saved and
  unsaved) carry over by themselves; you pass only what is new. If the program
  file is gone, info = await stimma.video.fetch(asset_id=42) writes it back
  into the workspace and returns the slots with their take ids and lengths,
  the saved hand changes ("edits"), the unsaved ones ("draft") and the
  timeline.

Another one like it (the next episode, the same for another product)
  info = await stimma.video.fetch(asset_id=42)      # writes its program
  # change the words in the program, keep its item ids and slot names
  r = await stimma.video.save("video.py", like=42, slots={"hook": [new_clip],
      "say-hook": [new_line], ...}, title="Episode 2")
  stimma.show(r, role="final", artifact=True, title="Episode 2")
  like= makes a new video and leaves 42 alone. The clips you pass take the
  place of the old ones, slots you leave out keep theirs (the music, a logo),
  and what the person did to the look by hand comes along: caption looks, sizes
  and places, volumes, transitions, the shape. Find the earlier video with
  stimma.library.search, or it is the one open beside the chat.

Adding to a plain clip
  A clip that was never built this way is a video of one shot: its item id and
  its slot are both "clip". To put something after it, before it or over it:
      info = await stimma.video.fetch(asset_id=42)   # writes video.py
      # add p.shot("ending", "ending") under p.shot("clip", "clip")
      r = await stimma.video.save("video.py", base=42, slots={"ending": [new]})
      stimma.show(r, role="final", revises=42, revision_note="Added an ending")
  It stays the same video, with the original as its first version. To make a
  separate video instead, leave out base= and give the clip a slot of its own.

More takes for a shot
  r = await stimma.video.save("video.py", base=42, slots={"stalls": [new1, new2]})
  appends the new takes to that slot (t3, t4, ...) and keeps the old ones, so
  the person can compare them. The video goes on playing the take it had: when
  the new one is the change they asked for, choose it with
  choose={"stalls": "t3"}. To swap a slot's takes out entirely, pass
  {"stalls": {"replace": [new1]}}.

What the person can change by hand
  In the side panel the person can change the shape of the video (wide, tall,
  square), pick a take for a shot, trim either end of
  a shot, change its length, speed, transition, volume or mute it, hold its
  last frame longer, fit or fill the picture and zoom or move it,
  let the shot move slowly over it, adjust its color, change the
  words, size, font, color, look, place, time on screen and fade of a text item,
  change how words and graphics come in, go out and move (their keyframes, in
  the panel or on the timeline, where they can be dragged along time),
  put a picture or clip on top of the shots, size and place it, and set how
  see-through it is and when it is seen, change the fades of a sound,
  remove a shot, reorder the shots, and turn the knobs your program declares.
  Those changes are tied to item ids, so keep every item's id the same when
  you rewrite the program, and the person's changes stay on it. They are kept
  automatically when you save again with base=. If an id disappears, its
  changes cannot apply; save reports them as hand edits that no longer match,
  so keep the old id or tell the person.
  If you change the speed or length of a shot to hit a total the person asked
  for, say so in your reply.
  When check or save reports shots removed or reordered by hand, leave them
  that way: do not put a shot back or re-sort the program unless asked.

When the person refers to a shot
  Their message starts with a "Referring to:" block, one line per part of a
  video they picked, like:
      Video item · **Stalls (0:02-0:06)** — in "Night market" `video-item:stalls`
  The text after video-item: is that item's id in your program (a shot, a
  color screen, a text or a sound); the name in quotes is the video's title, and the
  video they have open is the artifact in your context. Change that item in
  the program, then save with base= and show with revises=.'''

OVERVIEW = "\n\n".join((_WORKFLOW, _SLOTS, _REVISIONS))

_BASICS = '''\
The program

One .py file. It may import nothing except math. Two names are provided:
production (the decorator) and FULL (the whole frame, for crop=). Decorate one
build function; it receives p.

  @production(width=1280, height=720, fps=24, background="#000000")
  def build(p):
      ...

width and height are the finished video's size, in the shape of the clips.
Clips smaller than 720 on the short side: enlarge the frame to 720 or more
there (640x384 clips: 1200x720), so the words are drawn sharp; the clips fill
it by themselves. Sizes and boxes given in pixels are pixels of this frame.

Times are in seconds. Every item has an id, unique in the program; keep it
stable across rewrites, because the person's hand changes are tied to it. Each
item call returns an item with .id, .start, .duration and .end.'''

_KNOBS = '''\
Knobs (the person can turn these; the value is their setting, else the default)
  A knob is for what no single hand change does: something that touches several
  items at once, or a choice you planned. The length of one color screen or shot, the
  words or size of one text and the volume of one sound already have controls of
  their own; a knob for the same thing would disagree with them.
  Name a knob so that turning it up gives more of what its name says (a
  "Length" knob makes the video longer, not shorter), and give it a step that
  suits its range.
  p.number(name, default, *, min, max, step=0.05, label=None) -> float
  p.toggle(name, default, *, label=None) -> bool
  p.choice(name, default, *, options, label=None) -> value
      options is a list of (value, label)
  p.subset(name, default, *, options, label=None) -> list
      an ordered choice of several options'''

_TAKES = '''\
Facts about the clips
  p.take(slot) -> the slot's chosen take: .id, .kind ("clip", "still" or
      "audio"), .duration (None for a still), .lufs, .heard (from, to), .width, .height, .fps,
      .has_audio, .bpm (music with a steady beat), .marks (name -> seconds)
      and .mark(name)
  p.now   where the main track currently ends
  p.last  the last item on the main track
  p.fit(crop, take, area, max_scale=None) / p.fill(crop, take, area)
      a box in output pixels: the cropped picture fitted inside, or covering,
      area ({"x", "y", "w", "h"})'''

_SHOT = '''\
The main track (one item after another)
  p.shot(id, slot, *, src=None, last=None, until=None, dur=None, hold=False, crop=None,
         box=None, fit="fill", transition=None, level=None, volume_db=0.0,
         mute=False, move=None, adjust=None, label=None)
      src=(a, b) is the part of the take to use (default: all of it).
      last= is how long the shot stays, in seconds or as p.take(voice slot): as
      long as that voice. A longer clip is cut, a shorter one plays a little
      slower and then holds its last frame. Use it whenever a shot has to fit
      something; there is no need to compare lengths yourself.
      until= is the same, given as the time in the video at which it ends.
      level= is how loud its own sound should be (see Sound).
      dur retimes that part to exactly this length (default: its own length).
      hold=True shows the frame at src[0] for dur. A still needs dur.
      crop={"x": 0.1, "y": 0.0, "w": 0.8, "h": 0.6} is a part of the source
      frame in fractions (default FULL); rarely needed, as a clip of another
      shape is cut to fill by itself, around the faces in it. box is
      the area for the picture in output pixels (default: the whole frame).
      The picture always keeps its shape: fit="fill" covers the area and cuts
      off what falls outside it, fit="fit" fits it inside the area.
      transition into this shot: ("cut", 0), ("dissolve", seconds),
      ("wipe", seconds) or ("dip", seconds, "#000000"). Dissolve and wipe
      overlap this shot with the one before by their length; a dip fades the
      one before out to the color and this one back in from it, half the
      length each, so it does not change the video's length.
      move= moves slowly over the picture for as long as the shot lasts, which
      brings a still to life: "in", "out", "left" or "right", or with how far,
      ("in", 0.3) (default 0.15).
      adjust= changes how the picture looks, each from -1 to 1 with 0 for as it
      is: {"brightness": 0.2, "contrast": 0.1, "saturation": -0.3, "warmth":
      0.2}. Small steps (0.1 to 0.3) go a long way; use it to match clips that
      were made separately, or for a look asked for. Don't grade the pictures
      themselves: the person can change adjust= afterward, not that.
      Times snap to whole frames.
  p.card(id, *, dur=None, last=None, color="#000000", transition=None,
         label=None)
      a color screen: a solid color on the main track, for dur seconds, or
      last= like a shot

Above the main track
  p.layer(id, slot, *, over, src=None, dur=None, hold=False, crop=None,
          box=None, fit="fit", opacity=1.0, adjust=None, label=None)
      a second picture for exactly as long as over (an item or a list of
      items) runs, e.g. picture in picture. The clip plays at normal speed and
      holds its last frame if it is shorter; dur= retimes it to that length.
      box is its area; the picture fits inside it (or fills it with
      fit="fill").'''

_TEXT = '''\
  p.text(id, text, *, over=None, at=None, dur=None, style="caption", size=None,
         look="plain", font=None, weight=None, italic=None, color=None,
         fill=None, align=None, position=None, fade=None, label=None, ...)
      words above everything, for as long as over runs, or from at for dur.
      style: "title" (large, centered), "caption" (lower third), "label" (small,
      upper left). position=(x, y) puts the text's center at fractions of the
      frame. Words wrap by themselves and the sizes suit the frame: leave size
      and position out until frames show a reason. check says how many lines
      each text takes; never measure letters yourself. For fewer lines use
      fewer words or a smaller size= (pixels), the same for all of a kind; for
      one height give them all the same position=.
      Text over items fades in and out with their dissolves and dips;
      fade=seconds sets its fade in and out instead.

      How the words look. look= is where to start; every setting below changes
      it, and the person can change any of them afterward:
        "plain" (a soft shadow), "pill" (a rounded box behind each line),
        "outline" (a thick edge, for loud social captions), "neon" (white
        letters with a colored glow, best over dark pictures), "lower_third"
        (a dark bar, at the left: a name under a speaker), "editorial" (an
        italic serif, quiet and designed), "bold_condensed" (tall capitals),
        "poster" (heavy capitals with a long shadow).
      font= one of these, by kind:
        sans: Inter (the default), Montserrat, Space Grotesk, Archivo Black,
          Liberation Sans
        display: Playfair Display, DM Serif Display, Anton, Bangers
        serif: Fraunces, EB Garamond, Liberation Serif
        condensed: Oswald, Bebas Neue
        script: Great Vibes, Dancing Script, Pacifico, Caveat, Patrick Hand
        mono: JetBrains Mono, Liberation Mono
        rounded: Nunito, Fredoka, Jua, Zen Maru Gothic
      weight= 100 (thin) to 900 (black), 400 regular, 700 bold; a font without
      that weight uses its nearest. italic=True; caps=True for capitals.
      tracking= space between letters in thousandths of the letters' size
      (40 is airy, -20 tight); line_height= 1.2 is normal; wrap= how wide the
      lines may run, as a fraction of the frame width (0.88).
      color="#RRGGBB" for the letters; fill= the same or a gradient:
      {"colors": ["#FF6B6B", "#FECA57"], "direction": "horizontal"} (or
      "vertical", "diagonal"), or a named one {"gradient": "sunset"}: sunset,
      ocean, purple, fire, neon_pink, mint, gold, rainbow, cosmic, peach,
      arctic, lime.
      These take a dict of their settings, True for their defaults, or False to
      turn them off. Sizes are fractions of the letters' size, so they keep
      their proportions; "auto" colors set the words off from the picture:
        stroke={"paint": "auto", "width": 0.08, "behind": True}
        shadow={"color": "auto", "opacity": 0.55, "blur": 0.08, "x": 0, "y": 0.04}
        box={"paint": "auto", "opacity": 0.75, "padding": 0.35, "radius": 0.35,
             "lines": True}  (radius 1 is fully round; lines=False is one box
             around all of them; paint takes a gradient too)
        glow={"color": "#FF3FD8", "size": 0.4, "strength": 1.2}
        long_shadow={"color": "auto", "length": 0.6, "angle": 45, "fade": 0}
        knockout=True cuts the letters out of their box.
      emphasis= words to set apart, each in its own color, weight, font or
      with a highlight behind it: emphasis=[{"words": "the quiet part",
      "fill": "#FFD84D", "weight": 900}] or {"words": "now", "highlight":
      "#FF4D2E"}. A bare string makes those words yellow. One or two words of a
      title, not whole sentences.
      Pick what suits the video, and keep all captions of one video alike and
      off the faces.'''

_MOTION = '''\
      How the words move. enter= and exit= are ways in and out; each is written
      out as keyframes the person can change:
        enter: "fade", "slide", "pop", "blur", "spread" (letters close in),
          "wipe", "typewriter", "words" (one word after another), "letters",
          "draw" (the outlines draw themselves on)
        exit: "fade", "slide", "pop", "blur", "spread", "wipe"
      A dict sets more: {"kind": "slide", "dur": 0.6, "from": "left" (or
      "right", "up", "down"), "delay": 0.2, "ease": "overshoot"}. Words that
      come in as a voice says them: enter={"kind": "words", "follow": line},
      where line is what p.audio returned for a voice made from words.
      motion= keyframes of your own, by property: each keyframe is (seconds,
      value) or (seconds, value, ease); seconds count from the words' start,
      or before their end when negative (-0.5: half a second before the end).
      Properties: x and y (a shift, as a fraction of the frame's width and
      height), scale (1 is as drawn), rotation (degrees), opacity (0 to 1),
      blur (of the letters' size), color ("#RRGGBB"), tracking, reveal (0 to 1,
      with "by": "letters", "words", "typewriter" or "wipe") and draw (0 to 1).
      Eases (how it arrives at that keyframe): "smooth" (the default),
      "linear", "out" (slows down), "in" (speeds up), "snappy", "overshoot",
      "anticipate".
        p.text("hi", "Hello", over=a, style="title", enter="pop",
               motion={"rotation": [(0, -6), (0.8, 0, "overshoot")]})
  p.move(item, **keyframes)
      adds keyframes to words already declared, e.g. on the music's beats:
        t = p.text("drop", "Tonight", over=b, style="title", look="poster")
        p.move(t, scale=p.pulse(p.beats("music"), of=t))
  p.pulse(times, *, of, amount=1.08, length=0.25, prop="scale")
      keyframes that kick prop up at each of times (seconds of the video) that
      falls while `of` is shown, and settle again within length.
  p.word_times(line)
      (word, start, end) for each word of a voice line made from words, in
      seconds of the video: as heard in the recording. Where that is not known
      yet they are spread over its speech by the words' lengths, so close, not
      exact. A recorded voice works too, once its words are known: until then
      its captions and this list stay empty, and check says so. Reading its
      transcript makes them known. The person can choose another take of the
      line, which may be heard a little differently: look a word up without its
      punctuation or case, and with a time to fall back on, next((... if ...),
      2.0).'''

_GRAPHICS = '''\
Graphics
  Shapes, arrows, callouts, lower thirds, icons, counters, progress bars and
  captions. Each is shown over items (over=) or from at= for dur=, above
  everything, like text, and takes enter=, exit=, motion= and fade= the same
  way. Places are fractions of the frame: x across, y down; a box is (x, y,
  width, height). Widths are fractions of the frame's short side (0.008 is a
  firm line). glow= and shadow= take a dict of settings or True, as for text.
  The person can change every setting, move graphics and change their size.
  p.arrow(id, start, end, *, bend=0, color="#FFFFFF", width=0.008,
          head="arrow-solid", tail="none", hand=False, ...)
      an arrow from start to end; bend (-1 to 1) curves it. It draws itself
      on unless enter= says otherwise. Ends: none, arrow, arrow-solid,
      circle, circle-solid, square, square-solid, bar. hand=True looks drawn
      by hand.
  p.callout(id, kind="circle", *, box, color="#FFD84D", width=0.007, hand=True,
            dim=0.6, ...)
      points something out in the picture: "circle" (a loop round box),
      "highlight" (a marker stroke across it), "underline", "bracket"
      (corners), "spotlight" (darkens everything else; dim= how much).
      enter={"kind": "draw", "dur": 0.8} draws it on.
  p.shape(id, shape="rect", *, box, fill="#FFFFFF", stroke=None, radius=0.25,
          sides=6, hand=False, ...)
      "rect", "rounded", "ellipse", "polygon", "star" (sides= points) or
      "line" (corner to corner of box). fill= a color or gradient, False for
      none; stroke={"paint": "#FFFFFF", "width": 0.006}. Bars and panels
      behind words, frames, dividers.
  p.lower_third(id, name, role="", *, box=(0.06, 0.74, 0.5, 0.14),
                accent="#FFB000", panel="#111114", side="left", look=None,
                font=None, color=None, style=None, ...)
      a name and what they do on a bar with an accent; style= is a dict of
      text settings (as p.text takes) for the name.
  p.icon(id, name="check", *, box, svg=None, color="#FFFFFF", ...)
      check, cross, arrow, play, star, heart, pin, bolt, plus, dot, info,
      warning; or svg= the text of an SVG file (a logo), fitted into box.
  p.counter(id, start=0, end=100, *, place=(0.5, 0.5), decimals=0, prefix="",
            suffix="", separator=True, look=None, ...)
      a number that counts up over its first 1.5 s, centered on place;
      motion={"progress": [(0, 0), (3, 1, "out")]} counts at another pace.
  p.progress_bar(id, *, box=(0.2, 0.86, 0.6, 0.02), value=1.0,
                 color="#FFFFFF", track="#FFFFFF", track_opacity=0.25,
                 radius=1.0, steps=0, ...)
      a bar filled to value; keyframe motion={"progress": [...]} to fill it
      over time; steps=5 makes it five dots ("step 2 of 5").
  p.drawing(id, source, *, box=(0, 0, 1, 1), props=None, moving=False,
            rate=12, ...)
      a graphic of your own: the text of a doodla program, as stimma.draw
      takes, drawn into box and fitted there keeping its shape. Leave out
      p.background(): whatever it does not draw shows the video. props= sets
      its settings. moving=True draws it again rate times a second, with t
      the seconds since it came on; that is slower than the graphics above,
      so use those where they do the job and keep rate low.
  p.captions(id, line, *, place=(0.5, 0.86), group=4, mode="highlight",
             accent="#FFD84D", look="bold_condensed", ...)
      what a voice line says (what p.audio returned for a voice made from
      words, or for a recorded voice whose words are known), group words at a
      time, each picked out as it is heard (see p.word_times):
      "highlight" (a marker behind it), "color", "pop" (bolder) or "plain".
      It lasts as long as the line.'''

_TEMPLATES = '''\
Templates
  Ready-made titles made of ordinary parts, sized and moving well: pick one and
  fill it in. Each part has the id <id>-<part> and is changed like any item, by
  the person or by you (look, words, motion, timing). Over items or at/dur like
  text; background="#RRGGBB" puts a color behind it; without=("rule",) leaves
  parts out. Call them what they are when you talk to the person: an opening
  title, a lower third, a quote, a chapter title, an end screen.
  p.template(id, "title", *, over=None, at=None, dur=None, title="Title",
             subtitle="", accent="#FFB000", look="plain", font=None,
             color="#FFFFFF", background=None, without=())
      an opening title. parts: background, title, rule, subtitle
  p.template(id, "lower_third", ..., name="Name", role="", accent="#FFB000")
      part: bar
  p.template(id, "quote", ..., quote="Quote", by="", accent="#B5401F",
             look="editorial")
      parts: background, marks, quote, by
  p.template(id, "chapter", ..., number=1, title="Chapter", accent="#FFB000",
             look="bold_condensed")
      a chapter title. parts: background, number, rule, title
  p.template(id, "end", ..., title="Thanks for watching", action="", link="",
             icon=None, accent="#FFB000")
      an end screen. parts: background, icon, title, action (a pill), link
  It returns its parts by name: parts = p.template(...); parts["title"].
  To take one out, delete its p.template call: every part goes with it. To
  drop one part, name it in without=. The person removes a whole template at
  once too; check and save then report it as removed, whole.
  When none fits, make your own the same way: a def in the program that
  declares a few parts with p.text, p.shape and the rest, and call it.'''

_END = '''\
The end
  p.fade_out(seconds=1.0)
      fades the picture and the sound out at the end. A video that just stops
      feels cut off: end on this, a color screen, or a shot that settles.'''

_SOUND = '''\
Sound
  level= is how loud something should sound, in LUFS (nearer 0 is louder); the
  gain is worked out from the recording. A voice: -16. A clip's own sound: -24,
  about -34 while a narrator talks over it, -16 when somebody speaks in it.
  p.audio(id, slot, *, at, level=None, src=None, gain_db=0.0, fade_in=0.0,
          fade_out=0.0, envelope=(), label=None)
      a stretch of sound starting at at: a spoken line, an effect. For a spoken
      line put at= at its shot's start, so the line goes with the shot, and make
      label= the words spoken: it is how the person tells the lines apart.
  p.music(id, slot, *, level=-20, under=-30, quiet_over=(), at=0.0,
          until=None, fade_in=0.5, fade_out=1.5, label=None, loop_beats=None)
      music from at to the end of the video, whatever its length: repeated when
      the recording is too short, faded out at the end, and brought down to
      under while a p.audio line is heard. quiet_over= are shots in which
      somebody speaks. One call does all of it. For other music from some shot
      on, end the first there and start the second, giving the shot itself:
        p.music("winter", "winter", until=spring)
        p.music("summer", "summer", at=spring)
      On new videos the longest whole group of four beats that fits with a
      crossfade repeats automatically. Set loop_beats=16 to repeat a shorter
      phrase, even on a saved video with older timing. The intro plays once.
      Repeats start on the first beat. check reports the period and overlap.
      If no steady beat or too little music was found, check warns about the
      fallback to timed crossfades. Use a longer track or fewer beats.
  p.beats(slot, *, at=0.0, loop_beats=None)
      returns beat times in video seconds, including repeats. Use the same
      slot, start time and loop_beats as p.music. For cuts on every fourth beat
      of a 16-beat phrase, use this in video.py.
        beats = p.beats("music", loop_beats=16)
        for n, slot in enumerate(["run", "jump", "glow"], 1):
            p.shot(slot, slot, until=beats[4 * n])
        p.music("music", "music", loop_beats=16)
      To inspect the timing outside the program, in run_code use
        grid = await stimma.video.beats(track, loop_beats=16, at=0, until=155)
        print(grid["bpm"], grid["beats"][:8], grid["period"], grid["crossfade"])
      until defaults to the audible length from at, up to 900 s. measured=False means
      estimated beats, and loop_beats=None in the result means a timed join.
      Use this grid directly. No need to measure tempo or loop files yourself.

What check says about sound
  check and save say how loud each part comes out and when a voice is heard. A
  line labeled with its words also says how fast they go. People speak two or
  three words a second; at more than four the voice has skipped some, so make
  that line again. A voice with long pauses is made tighter with
  short = await stimma.video.tighten(line), a new sound to use in its place.
  "cut off" means the item ends before the voice does.'''

_ERRORS = '''\
Errors (an unknown slot, a repeated id, a shot with less than a frame of
media, any Python error) stop the run; check and save report the message and
the program line.'''

PROGRAM = "\n\n".join((_BASICS, _KNOBS, _TAKES, _SHOT, _TEXT, _MOTION, _GRAPHICS,
                       _TEMPLATES, _END, _SOUND, _ERRORS))

EXAMPLE = '''\
A complete example

Generate the clips (several takes for "stalls" because the person asked for
options), write the program, check it, save it, show it.

  # video.py
  @production(width=1280, height=720, fps=24, background="#000000")
  def build(p):
      length = p.number("length", 1.0, min=0.6, max=1.6, step=0.1, label="Length")
      music_on = p.toggle("music", True, label="Music")

      p.card("opening", dur=2.0 * length, color="#0B0D11")
      p.text("title", "Night market", over=p.last, style="title")

      a = p.shot("arrive", "arrive")
      b = p.shot("stalls", "stalls", src=(0.5, 4.0), transition=("dissolve", 0.4))
      p.text("cap-stalls", "Every stall has a story", over=b, style="caption")
      c = p.shot("lantern", "lantern", dur=3.0 * length,
                 transition=("dip", 0.5, "#000000"))

      if music_on:
          p.music("music", "music")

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

From clips somebody gives you (a trip, a party, a day at work): look at them all
once, pick the best two or three seconds of each from the frames and from when
something is heard, and cut. Look closer only at a clip where the moment is
unclear. Their own sound is part of it:

  best = [("cake", 1.0, 3.2), ("laugh", 0.4, 3.0), ...]   # slot, from, to
  for slot, a, b in best:
      s = p.shot(slot, slot, src=(a, b), level=-18 if slot == "laugh" else -28)
  p.text("hello", "Happy birthday, Leo!", over=first_shot, style="title")
  p.music("music", "music", under=-34, quiet_over=[laugh_shot])

Clips of another shape fill the frame, cut around the faces in them; fit="fit"
shows one whole.

With a narrator, make the voice lines together with the clips, and let each shot
last as long as its line:

  @production(width=1200, height=720, fps=24)
  def build(p):
      def step(id, words, caption):          # slots "pour" and "say-pour"
          s = p.shot(id, id, last=p.take("say-" + id), level=-34)
          p.audio("say-" + id, "say-" + id, at=s.start + 0.2, level=-16, label=words)
          p.text("cap-" + id, caption, over=s, look="pill")
      step("pour", "First, pour the water in slowly.", "1. Pour slowly")
      step("wait", "Then wait for one minute.", "2. Wait a minute")
      p.card("closing", dur=2.5, color="#0B0D11", transition=("dip", 0.4))
      p.text("end", "That's it", over=p.last, style="title")
      p.music("music", "music")
      p.fade_out(0.8)

Lines of one narrator come from one voice: make the first line, then clone that
voice for the rest when a tool can, or keep the same voice and seed.

Later, "make the lantern shot longer" (the video is asset 42): change dur= on
"lantern" in video.py, then

  r = await stimma.video.save("video.py", base=42)
  stimma.show(r, role="final", revises=42, revision_note="Longer lantern shot")'''

_MONTAGE = r'''A first cut from many clips with their own dialogue and one music track

Keep stimma.state["shots"] in play order. Give each shot a stable, unique
slot and keep its source id and line. Add media_id when its clip is ready,
src=[start, end] in seconds for trims, or reject=True to leave it out.
Put the music media id in stimma.state["song"]. Reserve song and bed for it.
If the shot list is missing, await stimma.library.inventory(scope="chat")
returns clips with their source ids and any saved dialogue in row.speech.
For a word's timing or a missing transcript use await stimma.transcript(media_id).
For example, one finished shot might be
  {"slot": "gate", "source": 10, "line": "We're in!", "media_id": 21, "src": [0.2, 1.8]}

Once enough shots are ready, run this together. Adapt the size and title.
It writes a new program with the choices in it, so the saved video stays
editable without the chat. Leave out loop_beats for automatic timing.

  ready = [s for s in stimma.state["shots"] if s.get("media_id") and not s.get("reject")]
  slots = {s["slot"]: [s["media_id"]] for s in ready}
  slots["song"] = [stimma.state["song"]]
  with open("montage.py", "w") as f:
      f.write("@production(width=1280, height=720, fps=24)\ndef build(p):\n    shots = []\n")
      for s in ready:
          key, line, src = s["slot"], s.get("line"), s.get("src")
          f.write(f"    shots.append(p.shot({key!r}, {key!r}, label={line!r}, src={src!r}))\n")
      f.write('    p.music("bed", "song", quiet_over=shots, loop_beats=16)\n')
  r = await stimma.video.save("montage.py", slots=slots, title="Night market")
  stimma.show(r, role="final", artifact=True, title="Night market")
  print(len(ready), r.duration, r.summary.get("music_loops"), r.summary["warnings"])

Tell the person what is missing. For the next cut, use stimma.video.help("revisions")
to edit the saved program and add just the new takes.'''

_LOOK = '''\
In run_code use print(await stimma.video.look(clips, count=5)) once for up
to 40 items. Pass a list or separate arguments. Each item can be a media id,
workspace path, tool result, {"media_id": 42} or {"media": 42, "label": "Gate"}.
The result includes dimensions, timing, sound levels, any steady tempo and
paths for view_image. Clips appear in rows and stills in labeled grids of
up to 16. Use detail="high" to read the labels. To compare starting frames
from the library, pass the items from one inventory page directly.
  page = await stimma.library.inventory(["gate", "crowd"], filters={"media_types": ["images"]})
  if page["items"]:
      print(await stimma.video.look(page["items"]))

For a closer look at one video use
  print(await stimma.video.frames(clip, times=[0.5, 1.5]))
or pass count=6 for evenly spaced frames. The result is a workspace path.
Keep your picks, trims and rejections in stimma.state so you can cut from
them after the pictures leave context.'''

_TOPICS = {
    "overview": OVERVIEW, "workflow": _WORKFLOW, "quickstart": FIRST_CUT,
    "tools": 'Use print(stimma.video.help("tools")) in run_code to list available generators in this workspace.',
    "look": _LOOK, "frames": _LOOK,
    "montage": _MONTAGE, "assembly": _MONTAGE,
    "slots": _SLOTS, "takes": _SLOTS, "take": _TAKES,
    "revisions": _REVISIONS, "fetch": _REVISIONS, "revise": _REVISIONS, "base": _REVISIONS,
    "save": FIRST_CUT, "check": FIRST_CUT,
    "shot": _SHOT, "shots": _SHOT, "card": _SHOT, "layer": _SHOT,
    "music": _SOUND, "beats": _SOUND, "audio": _SOUND, "sound": _SOUND, "tighten": _SOUND,
    "text": _TEXT, "motion": _MOTION, "move": _MOTION, "pulse": _MOTION,
    "graphics": _GRAPHICS, "captions": _GRAPHICS, "template": _TEMPLATES, "templates": _TEMPLATES,
    "knobs": _KNOBS, "fade_out": _END,
    "program": PROGRAM, "api": PROGRAM, "reference": PROGRAM,
    "example": EXAMPLE, "examples": EXAMPLE,
}


def video_help(topic: str | None = None) -> str:
    if topic is None or not str(topic).strip():
        return FIRST_CUT
    key = str(topic).strip().lower().removeprefix("stimma.video.").removeprefix("p.")
    if key in _TOPICS:
        return _TOPICS[key]
    if key in ("all", "everything"):
        return "\n\n".join((FIRST_CUT, OVERVIEW, _LOOK, _MONTAGE, PROGRAM, EXAMPLE))
    return f"Unknown topic {topic!r}. {_TOPIC_LIST}"


# ---------------------------------------------------------------------------
# What the agent is told, only while the switch is on
# ---------------------------------------------------------------------------

REMINDER = (
    "<system-reminder>\n"
    "Videos made of more than one clip, or with titles, captions, music or a voiceover, are built with "
    "stimma.video inside run_code, like the rest of the stimma SDK: generate the clips with the "
    "video tools, write a small program that places them on a timeline, then "
    "stimma.video.check / .save and stimma.show with artifact=True. print(stimma.video.help()) gives a short "
    "first-cut example. Pass 'tools' for available generators, 'shot' for trims, 'montage' to assemble saved shots "
    "or 'music' for beat-aligned loops. "
    "Never deliver such a video as one flat file from ffmpeg, "
    "stimma.join_video or seamkit.join, whatever a skill says about joining shots: the person could not open its shots, "
    "change its words or swap a take. seamkit is only for pieces that must play as one unbroken shot; "
    "use what it returns as a single take.\n"
    "Any video can be changed the same way, also a plain clip the person made or uploaded: to add to it, "
    "trim it or put words or sound on it, use base=<asset id> (stimma.video.fetch(asset_id=...) writes its "
    "program), and show the result with revises=<asset id>, so it stays the same video. The person can "
    "change any video by hand too.\n"
    "Keep source and clip ids, lines, trims and rejections in stimma.state['shots'] as you go. Look at the clips "
    "together once (stimma.video.look). Show the first usable cut before optional polish. Remake a clip on your own only "
    "when it plainly fails the request, and once at most; then show what you have, say what is off, and let "
    "the person judge. They would rather pick between takes than wait for a perfect one.\n"
    "</system-reminder>"
)

QUICK_REF_LINE = (
    "\n  Videos from several clips: write video.py (@production), then await stimma.video.check('video.py', slots={...}) / "
    ".save('video.py', slots={...}, base=asset_id) / .fetch(asset_id=...) / .look(*clips) / .frames(video) / .beats(track). "
    "print(stimma.video.help()) for a first cut or .help('music') for loops."
)

_METHODS = {
    "video.beats": (
        "await stimma.video.beats(music, *, loop_beats=None, at=0.0, until=None) -> dict",
        "Inspect the same beat grid, tempo, loop period and crossfade as p.beats and p.music.",
    ),
    "video.check": (
        "await stimma.video.check(file, *, slots=None, base=None, like=None, choose=None) -> dict",
        "Run a video program and summarize its timeline. Renders nothing.",
    ),
    "video.save": (
        "await stimma.video.save(file, *, slots=None, base=None, like=None, choose=None, title=None, tags=None) -> VideoResult",
        "Run, render and save a video built from clips; show it with stimma.show(r, role='final', artifact=True | revises=id).",
    ),
    "video.fetch": (
        "await stimma.video.fetch(*, asset_id, dest=None) -> dict",
        "Write a saved video's program back into the workspace; returns slots, takes, edits, draft and timeline.",
    ),
    "video.look": (
        "await stimma.video.look(*clips, count=None) -> str",
        "Review clips, sounds and stills together. Lists their details and labeled sheets for view_image.",
    ),
    "video.tighten": (
        "await stimma.video.tighten(voice) -> str",
        "A voice without its long pauses, as a new workspace file to use as a take; says how much shorter it is.",
    ),
    "video.frames": (
        "await stimma.video.frames(video, *, count=6, times=None) -> str",
        "A picture of frames of a clip or video, with their times, to look at with view_image. Returns its workspace path.",
    ),
    "video.help": (
        "stimma.video.help(topic=None) -> str",
        "First-cut example and topic list. Pass 'tools' for generators, 'all' for the full reference.",
    ),
}


async def video_reminder(session, chat=None, artifact_context=None) -> str:
    """The context reminder about stimma.video, or "" while the switch is off (and in flow chats).

    With a video open beside the chat it goes on to say what that video is right now.
    """
    from productions.switch import productions_enabled

    if getattr(chat, "flow_id", None) is not None:
        return ""
    try:
        if not await productions_enabled(session):
            return ""
    except Exception:
        return ""
    try:
        shown = await open_video(session, artifact_context)
    except Exception:  # the video on screen is a help to the agent, never a reason to stop a turn
        from core.logging import get_logger

        get_logger(__name__).warning("could not describe the open video", exc_info=True)
        shown = ""
    return "\n".join(part for part in (REMINDER, shown) if part)


MAX_PROGRAM_CHARS = 6000
MAX_SUMMARY_LINES = 80


async def open_video(session, artifact_context) -> str:
    """What the video open in the side panel is, with the changes by hand not saved yet, or ""."""
    from core.profile_context import get_current_profile
    from database import Asset, AssetRevision, MediaItem
    from productions import bundle as B
    from productions import runner
    from productions.sdk import format_summary

    asset_id, revision_id = ((artifact_context or {}).get(k) for k in ("asset_id", "revision_id"))
    if not asset_id or not revision_id:
        return ""
    asset, revision = await session.get(Asset, int(asset_id)), await session.get(AssetRevision, int(revision_id))
    if asset is None or asset.deleted_at is not None or revision is None or revision.asset_id != asset.id:
        return ""
    media = await session.get(MediaItem, revision.primary_media_id)
    try:
        stored = await B.load_production_source(session, revision.primary_media_id, get_current_profile())
    except B.ProductionSourceMissing:
        return ""
    draft = None
    if asset.current_revision_id == revision.id:
        draft = B.prune_draft(stored.get("edits"), await B.get_draft(session, asset.id))
        draft = draft if B.has_edits(draft) else None
    edits = B.merged_edits(stored.get("edits"), draft)
    slots = await B.with_hand_clips(session, stored.get("slots") or {}, edits)
    title = f" \"{asset.title}\"" if asset.title else ""
    lines = [
        f"The video open beside this chat is asset {asset.id}{title}, version {revision.revision_number} "
        f"(media_id={media.id}). \"The video\" and times like 0:05 mean this one."
    ]
    if draft:
        lines.append("The person has changed it by hand and not saved yet. What follows includes those changes; "
                     f"saving with base={asset.id} keeps them.")
    source, filename = str(stored.get("program_source") or ""), B.safe_program_name(stored.get("filename"))
    timeline = None
    try:
        timeline = await runner.run_program(program_source=source, filename=filename, slots=slots, edits=edits,
                                            rules=stored.get("rules"))
        summary = format_summary(runner.summarize_timeline(timeline))
        lines.extend(summary[:MAX_SUMMARY_LINES])
        if len(summary) > MAX_SUMMARY_LINES:
            lines.append(f"  ... {len(summary) - MAX_SUMMARY_LINES} more lines: see stimma.video.fetch(asset_id={asset.id})")
    except runner.ProductionProgramError as exc:
        lines.append(f"Its program fails with these changes: {exc}")
    if stored.get("plain_clip"):
        lines.append("It is a plain clip, so far a video of that one shot.")
    if len(source) <= MAX_PROGRAM_CHARS:
        lines += ["Its program:", source.rstrip()]
    lines.append(
        f"To change it: await stimma.video.fetch(asset_id={asset.id}) writes that program to {filename}; edit the file, "
        f"then r = await stimma.video.save(\"{filename}\", base={asset.id}, slots={{...new clips only...}}) and "
        f"stimma.show(r, role=\"final\", revises={asset.id}, revision_note=\"...\")."
    )
    selected = artifact_context.get("video_selected")
    if isinstance(selected, str) and timeline is not None:
        item = next((i for i in B._timeline_items(timeline) if i.get("id") == selected), None)
        if item is not None:
            what = "words" if item.get("kind") == "text" else "sound" if item.get("kind") == "audio" else "shot"
            lines.append(f"The person has one {what} selected in the editor right now: {selected} (\"{item.get('label')}\"). "
                         f"\"This\", \"this one\" and \"it\" mean that {what} alone: change only {selected}, and leave the "
                         "rest of the video as it is. A request that names something else, or the whole video, is about that.")
    return "<system-reminder>\n" + "\n".join(lines) + "\n</system-reminder>"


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
        marker = "\n  Everything else:"
        return text.replace(marker, QUICK_REF_LINE + marker, 1) if marker in text else text + QUICK_REF_LINE

    @wraps(method_help)
    def get_sdk_method_help(name: str) -> str:
        if productions_enabled_cached():
            key = str(name or "").strip().lower().removeprefix("stimma.").removesuffix("()")
            if key in _METHODS:
                signature, summary = _METHODS[key]
                topic = key.removeprefix("video.")
                return f"{signature}\n\n{summary}\n\n{video_help(None if topic == 'help' else topic)}"
            if key.startswith("video."):
                return video_help(key.removeprefix("video."))
            if key == "video":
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
        line = "\n  Video - look, beats, check, save, fetch, frames, help for videos built from clips with a program"
        return text.replace(marker, line + marker, 1) if marker in text else text + line

    return get_sdk_quick_ref, get_sdk_method_help, get_sdk_overview
