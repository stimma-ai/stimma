"""The Stimma SDK's manual: files in ``.stimma/help/``, and ``stimma.help(topic)`` in run_code."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SDKMethodHelp:
    name: str
    signature: str
    summary: str
    details: str
    group: str
    is_async: bool


SDK_HELP: dict[str, SDKMethodHelp] = {
    "state": SDKMethodHelp(
        name="state", signature="stimma.state[key] = value",
        summary="Save a JSON snapshot for later run_code and run_file calls in this chat.",
        details="""Use a string key for each piece of work. Save choices, IDs, measurements and
rejections as you go. Read with rows = stimma.state['shots'], edit rows, then
assign stimma.state['shots'] = rows again to save the changes. list(stimma.state)
lists keys. del stimma.state['shots'] removes one. Keys appear beside your notepad.
Store media IDs or paths instead of live objects. The workspace file _state.json
holds up to 256 KiB. Use separate files for larger data.""",
        group="core", is_async=False,
    ),
    "recall": SDKMethodHelp(
        name="recall", signature="await stimma.recall(match=None, *, limit=12, offset=0)",
        summary="Recover earlier Python output from this chat after it leaves context.",
        details="""With no argument, list recent saved run_code and run_file outputs, newest
first. A string filters by part of the label, filename or a task id like "bg-2".
Each row has id, label and chars. Background runs also have task_id. Pass the
integer id to read the original text (the completion report for background
work). Slice it or parse it in Python. For running tasks see stimma.tasks.
For generated media use stimma.library.inventory(scope='chat').""",
        group="core", is_async=True,
    ),
    "long-work": SDKMethodHelp(
        name="long-work",
        signature="Long-running work: loops, open-ended runs, and changing course",
        summary="Patterns for steps that build on each other and for generating until the user says stop.",
        details="""\
Run all of these with background=true, once, then end your turn: the task goes on
without you, results appear in the chat as they land, and the user can keep talking to
you. Show each result as it's made instead of saving them for the end.

## Until the user says stop, or until a time

One task that keeps going: workers inside a stream. Each worker starts its next call as
soon as its last one finishes, so no GPU waits for the slowest item of a batch. Never
sleep between calls. Write next_prompt() so the work keeps moving: new ideas, not the
same few prompts again.

  n = await stimma.tasks.workers(<tool>)      # how many keep this tool's GPUs busy
  async def worker():
      while True:
          r = await <tool>(prompt=next_prompt())
          stimma.show(r, role="final", title="Noir portraits")
  with stimma.stream("Noir portraits"):
      async with asyncio.TaskGroup() as group:
          for _ in range(n):
              group.create_task(worker())

When the user gave an end time, make it the loop's condition, so nothing new starts after
it: end = time.time() + 6 * 3600, then while time.time() < end: in place of while True:.

The loop needs no timer to keep going. Set one to come back yourself and look at the
results; to steer, cancel the task and start a new version (see Changing course):
  await stimma.timers.set(minutes, note, repeat=True)     # note: the goal and the end time
  await stimma.timers.list() / await stimma.timers.cancel(id)
Without repeat it fires once, which suits checking back on something later.

## A fixed list of independent calls

A video for each start frame, a set of prompts: one asyncio.gather. The queue runs them
as GPUs free up, and the chat shows one card with a slot for each. Show the results with
a title and that card takes it. Workers aren't needed: they'd hide the list from the
card, which could then only count the calls started so far.

## Each call needs the one before it

A plain loop, inside a batch that says how many are coming, so the card and the progress
bar can count.

  with stimma.batch("Tide line, extended", total=n):
      for i in range(n):
          clip = await <tool>(...)            # built on the previous clip
          stimma.show(clip, role="final", title="Tide line, extended")

## Changing course

await stimma.tasks.cancel(task_id) stops the task's code and whatever
it has queued; then start the new version. stimma.tasks.list() gives the tasks and
stimma.tasks.get(task_id) each generation's state, where it runs and how long it has been
generating; cancel(task_id, items=[...]) stops just those. stimma.tasks.run_time(tool)
says how long one call takes here.""",
        group="core",
        is_async=False,
    ),
    "writing-skills": SDKMethodHelp(
        name="writing-skills",
        signature="Writing and changing skills",
        summary="Where skill files live, what goes in one, and how to change a built-in skill.",
        details="""\
Skills are plain files under skills/ in your workspace (the user's installed stimpacks).
Edits are live on the next turn; there is no install step. Work with your file tools.

A new skill is skills/<slug>/SKILL.md: YAML frontmatter, then a markdown body.
  name            the slug
  display_name
  description     one sentence saying when it applies; this is how you'll find it later
  author          agent
  tags            optional
  environments    optional: chat / flow booleans, and tool: true or
                  tool: {task_types: [...]}. Leave it out for chat only.

Write the body as a brief to a capable assistant: the exact tools, models, parameter
values and order that made the work succeed, and what to avoid, without this
conversation's one-off details. Reusable Python goes in skills/<slug>/lib/<module>.py
with provides: [<module>] in the frontmatter; once the skill is invoked,
`import <module>` works in run_code.

Afterwards run skill(action="list"): it shows every skill with its path and any
loading problems. Describe the skill to the user in a couple of sentences and offer to
test it by invoking it on a fresh example. Refine it with edit_file. Read a skill's
file before describing or changing it.

Built-in skills (marked built-in in the list) are read-only. Before changing one, tell
the user it would mean making their own copy, which stops getting updates to the
built-in skill and may drift out of date, and ask first. Offer the alternatives: a new
skill of their own alongside it, or a note in memory. If they still want their own
version, copy the skill's folder to skills/<slug>/, keep the same name:, and edit the
copy. A local skill with the same name takes precedence over the built-in one
everywhere, and the list marks it as yours.""",
        group="core",
        is_async=False,
    ),
    "generated_tools": SDKMethodHelp(
        name="generated_tools",
        signature="from stimma.tools.<category> import <tool_name>",
        summary="Import STP generation tools from the generated .stimma/tools catalog.",
        details="""\
Generation tools are exposed as generated async Python functions.

Workflow:
  1. Inspect .stimma/tools/ to find available task categories.
  2. Inspect .stimma/tools/<category>/ to find real function names.
  3. Import the selected function from stimma.tools.<category>.
  4. Await it with flat keyword arguments.

Example:
  from stimma.tools.text_to_image import <tool>   # a real name from .stimma/tools/text-to-image/

  result = await <tool>(prompt="a cat in a garden", width=1024, height=1024)
  stimma.show(result, role="final")

Parallel execution:
  Use asyncio.gather() for independent batches such as prompt or seed sweeps.""",
        group="core",
        is_async=True,
    ),
    "contact_sheets.new": SDKMethodHelp(
        name="contact_sheets.new",
        signature="stimma.contact_sheets.new(title) -> ContactSheet; sheet.set_html(html_or_path); sheet.add_section(id, label, note=None, layout='rows', size='m', position='end') -> group_id; sheet.add(group_id, items, captions=None) -> tile ids; await sheet.publish(note=None) -> {asset_id, version, warnings}",
        summary="Present work for the user to review: an organized sheet they read in the chat's panel and rate, label and comment on.",
        details="""\
A contact sheet is your organized presentation of what the user should look
at: sections, notes, comparisons, and the questions you need answered, next to
the work they're about. Not a thumbnail dump: include only what is worth their
attention, in the order they should read it.

The sheet is HTML you write. Use kit elements wherever it shows media or asks
for review; everything else (headings, prose, layout, CSS) is yours:

  <stimma-section id="round-2" label="Round 2" note="What changed and why">
    <stimma-media-group layout="rows" size="m">     rows | masonry | uniform; s | m | l
      <stimma-media ref="812" caption="..."></stimma-media>   ref = media id, asset:<id>, or workspace path
    </stimma-media-group>
  </stimma-section>
  <stimma-columns><stimma-column>...</stimma-column></stimma-columns>
  <stimma-compare a="810" b="812" caption="Before and after"></stimma-compare>
  <stimma-choice id="direction" label="Which direction should I develop?">
    <stimma-option value="a" ref="801">Evergreen</stimma-option> ...</stimma-choice>
  <stimma-review rating="stars" labels="Hero, Needs retouch"></stimma-review>   rating style and labels
  <stimma-section label="References" rating="none">...</stimma-section>   pictures that aren't up for judgment
  <stimma-check id="ok-hero" for="hero">Approved</stimma-check>     for = a stimma-media id; shows on that picture
  <stimma-field id="brief" label="What should the next round explore?"></stimma-field>

Every sheet already has, without you adding it: a rating under each picture
(thumbs up/down), comments, your labels, and an overall feedback box at the
end. Thumbs when each picture gets a decision (keep or drop, approve or redo):
nearly every sheet. rating="stars" only when the pictures are variations of
one thing along a variable and how much better one is changes what you do
next. Compose on top of that. Anything about one
picture goes on that picture (labels, or a check with for=); never ask the user
to type which picture they mean, and don't add an "anything else?" field.

Pictures go in a stimma-media-group; one on its own is a featured picture,
shown larger, for a single hero. Many pictures (a dataset, a frame pull) go in
a group at size="s" or "m" so the set reads at a glance; the user opens any
of them full size. Pictures are never cropped. No scripts or external URLs. Give components ids
you'll keep: the user's answers and comments are tied to them.

  sheet = stimma.contact_sheets.new("Spring campaign directions")
  sheet.set_html("sheet.html")            # or build it up:
  group = sheet.add_section("round-1", "Round 1", "First pass", position="start")
  sheet.add(group, results, captions=[...])
  print(await sheet.publish("Round 1"))   # first publish opens it for the user

Keep the same sheet current as the work changes: open it, change it, publish
again. Each publish is a new version of the same sheet.""",
        group="contact_sheets",
        is_async=True,
    ),
    "contact_sheets.open": SDKMethodHelp(
        name="contact_sheets.open",
        signature="await stimma.contact_sheets.open(asset_id=None) -> ContactSheet; sheet.html(); sheet.write_html(path) -> path; sheet.append(element_id, html)",
        summary="Continue a published sheet (this chat's latest when no id): change it and publish the next version.",
        details="""\
  sheet = await stimma.contact_sheets.open()       # this chat's most recent sheet
  group = sheet.add_section("round-3", "Round 3", "Slower camera moves", position="start")
  sheet.add(group, new_results)
  print(await sheet.publish("Round 3"))

For bigger edits: path = sheet.write_html("sheet.html"), change it with
edit_file, then sheet.set_html(path) and publish(). Refs in a published sheet
read media:<id>. The review is tied to component ids: keep an id while its
review is open, and give an item a new id to start it fresh once you've acted on it.""",
        group="contact_sheets",
        is_async=True,
    ),
    "contact_sheets.review": SDKMethodHelp(
        name="contact_sheets.review",
        signature="await stimma.contact_sheets.review(asset_id=None) -> {answers, comments, unsent}",
        summary="Read the user's ratings, answers and comments on a sheet.",
        details="""\
When the user sends their review it arrives as a chat message. This returns the
whole review at any time: every answer (a picture's rating and labels, a
choice, overall feedback; with its text and the media it's about) and comment, each marked unsent if they haven't sent it yet. Markers on the
media are the user's own library marks; read them with the library if useful.""",
        group="contact_sheets",
        is_async=True,
    ),
    "packages.open": SDKMethodHelp(
        name="packages.open",
        signature="await stimma.packages.open(media_id_or_preview_folder) -> PackageDraft",
        summary="Edit a saved package or resume an unsaved preview snapshot, preserving files.",
        details="""Open the attached package's media id in a fresh or existing conversation.
manifest() lists member ids, recipe runs, exact paths and parameters. preview()
writes a workspace copy of all files, including _stimma/cover.src.html for editing.
Existing members, run outputs, paths, recipe versions, extras and cover are preserved.
Add new members/runs normally. For a replacement, use await pkg.replace_member(member_id,
workspace_path), then await pkg.rerun(run_id) for each affected run. Saving rejects
stale dependent runs. Other runs are carried unchanged even if recipes were upgraded.
Update the authored cover with set_cover(); save and show with revises=existing_asset_id.
For an existing loose extra, pkg.replace_file(manifest_path, workspace_path) keeps
its path/name. add_file always adds another file; replace_member targets members only.
This does not regenerate artwork or infer changes from edits to the preview folder.
Each code call has a fresh Python scope. preview() returns a resumable folder;
preview_html()/preview_pdf() return it as 'draft'. In the next code call use
await stimma.packages.open(preview_folder) to continue the exact inspected draft.
Opening the original integer media id starts from the original saved revision.
Load the Packaging skill for the full edit workflow.""",
        group="core", is_async=True,
    ),
    "packages.new": SDKMethodHelp(
        name="packages.new",
        signature="stimma.packages.new(title) -> PackageDraft; await draft.add_member(item, role=None); await draft.run(recipe, inputs, params=None); draft.add_file(path); await draft.manifest(); await draft.preview(); await draft.preview_html(width=1200); await draft.preview_pdf(); draft.set_cover(html_or_path); draft.set_tile(image); await draft.save() -> media_id",
        summary="Assemble a deliverable package: members, deterministic recipe runs, extras, and a cover.",
        details="""\
A package is what you hand over: masters, the derivative tree a recipe
produced (icon sets, logo variants, crops), loose extras, and a visual guide.
Members can be media ids, ToolResults, or workspace paths (saved with lineage).

  pkg = stimma.packages.new(title)
  member = await pkg.add_member(source)  # ToolResult, media id, or workspace path
  await pkg.run(recipe_id, {input_role: member}, chosen_params)
  print(await pkg.manifest())                 # actual member ids, run roots, file paths
  print(await pkg.preview())           # workspace snapshot; inspect before designing
  pkg.set_cover("cover.html")           # required for agent deliveries; validates now
  media_id = await pkg.save()
  stimma.show(media_id=media_id, role="final")  # first delivery only

For an update to an existing package, replace that last line with:
  stimma.show(media_id=media_id, role="final", revises=existing_asset_id,
              revision_note="What changed")
Use the asset_id from its display receipt (or packages.status(original_media_id)).
The same title does not preserve identity. A v1 receipt is a new asset, not a
revision; never describe it as replacing the earlier package.

Add any number of members, runs and loose files (pkg.add_file(path)).
await pkg.manifest() returns a snapshot without saving. await pkg.preview() returns a workspace
folder containing index.html and the files; use read_file/glob/view_image there.
Pass that folder to await stimma.packages.open(folder) in a later code call to
resume the unsaved draft. Both visual preview methods also return this as 'draft'.
await pkg.preview_html(width=390) returns {image, slices, width, height}: the
complete responsive HTML rendered at that width, plus readable image slices.
Inspect slices with view_image(detail="high") at phone and desktop widths
(for example 390 and 1200). These are screen previews, not PDF pages.
After set_cover(), await pkg.preview_pdf() returns {pdf, page_count, pages}:
workspace-relative paths to the exported PDF and its page PNGs. Use view_image
on those PNGs to check pagination, captions and custom print styles before save.
It uses the download exporter and does not create a library item.
Each run_code/run_file call has fresh Python locals. Resume the latest preview
folder to keep edits across calls, or keep the whole build in a workspace script.
Only save the completed package. preview() does not create a library item.

Recipes are deterministic and memoized; judgment (focal points, colors,
naming) goes in params. await stimma.packages.recipes() lists roles and params.
Naming: pass {"naming": {"template": "{slug}-{variant}-{color}", "case": "kebab"}}
to honor the user's filename conventions; platform-fixed names never change.""",
        group="packages",
        is_async=True,
    ),
    "packages.recipes": SDKMethodHelp(
        name="packages.recipes",
        signature="await stimma.packages.recipes() -> list[dict]",
        summary="List installed recipes with their input roles, constraints and parameters.",
        details="""\
Each entry has id, version, display_name, description, inputs (name, kind,
required, square, min_size, alpha), params (name, type, default, options) and
has_guidance. Read it before running a recipe so you gather the right masters
first: a recipe never generates anything, it only arranges what you give it.

  await stimma.packages.guidance(recipe_id)   # notes from that recipe, on demand

Fetch guidance for the recipe you settled on, not for all of them — that is
what keeps a profile with fifty recipes as cheap to work with as one.""",
        group="packages",
        is_async=True,
    ),
    "packages.cover": SDKMethodHelp(
        name="packages.cover",
        signature="draft.set_cover(html)  # arbitrary HTML/CSS/JS plus kit elements",
        summary="Author the package cover: free HTML with kit elements that reference members by ref.",
        details="""\
The cover is a responsive web page. Write any HTML, CSS and classic JS, and
use kit elements wherever the page touches package content:

  <stimma-media ref="m1" caption="Primary mark"></stimma-media>   member, run file path, or extra
  <stimma-grid><stimma-media ref="m1"/><stimma-media ref="m2"/></stimma-grid>   contact-sheet grid
  <stimma-files ref="r1"></stimma-files>                           browsable tree + downloads for a run
  <stimma-compare a="m1" b="m2" mode="slider"></stimma-compare>

Refs are member ids (m1), run ids (r1), or bundle-relative paths from the
manifest. Rules: no external URLs (bundle fonts and images as members),
no <script type="module">, unique ids. A cover that breaks a rule is
refused with the reason, so fix and save again. Author a cover before save(). The plain auto cover is a fallback for
packaging without an agent. Use await draft.manifest() for exact file refs.
Use stimma-appearance for light/dark variants and stimma-sizes for true-size rows.""",
        group="packages",
        is_async=False,
    ),
    "project_path": SDKMethodHelp(
        name="project_path",
        signature="stimma.project_path(*parts: str) -> Path",
        summary="Resolve a durable path inside the shared project workspace.",
        details="""\
Use this only in project chats. It returns a Path inside the shared project
workspace, which persists across multiple chats in the same project.

Example:
  manifest_path = stimma.project_path("process", "manifest.json")
  manifest_path.parent.mkdir(parents=True, exist_ok=True)
  manifest_path.write_text("{}")""",
        group="core",
        is_async=False,
    ),
    "show": SDKMethodHelp(
        name="show",
        signature="stimma.show(items, *, role='intermediate'|'final', title=None, revises=None, revision_note=None, artifact=False, parent_revision=None)",
        summary="Display media to the user. Sync; do not await.",
        details="""\
Display one or more images/videos to the user. Items can be ToolResult objects,
media IDs, workspace paths, or lists of those values.

role="final" commits the items to the user's library as Assets — use it for results
you produced for them. role="intermediate" is plain display: work-in-progress, and
reference material found or downloaded from elsewhere.

For a revision, pass one result with role="final", revises=<existing asset_id>,
and revision_note="What changed". This forwards the native show revision API;
the execution receipt returns the asset_id for later updates. Keep that asset
handle distinct from media_id. artifact=True creates an explicitly versioned
first result; it is mutually exclusive with revises. parent_revision optionally
branches from an older revision of the same asset.

Example:
  stimma.show(result, role="final", title="Final")
  stimma.show(updated, role="final", revises=asset_id, revision_note="Refined layout")
  stimma.show([a, b, c], role="intermediate", title="Work in progress")
  stimma.show(downloaded_paths, role="intermediate", title="Reference photos")""",
        group="display",
        is_async=False,
    ),
    "show_grid": SDKMethodHelp(
        name="show_grid",
        signature="stimma.show_grid(items, cols=3, *, role='intermediate'|'final', title=None)",
        summary="Display media in a grid layout. Sync; do not await.",
        details="""\
Use this for compact comparison sets.

Example:
  stimma.show_grid(results, cols=3, role="final", title="Prompt sweep")""",
        group="display",
        is_async=False,
    ),
    "library.inventory": SDKMethodHelp(
        name="library.inventory",
        signature="await stimma.library.inventory(query=None, *, markers=None, filters=None, limit=40, offset=0, scope='assets')",
        summary="Shortlist media matching any of several prompt terms, with sources, markers and saved dialogue.",
        details="""Pass a string or list of prompt terms in one call. The page contains
items, total and has_more. Each row has media_id, asset_id, file_format,
width, height, duration, markers, snippet, speech, parent_ids (direct source
media ids in input order) and file_unavailable. speech is a stored transcript
excerpt {"state", "text"} or None when unavailable. Searching does not start
transcription. Only scope='assets' includes markers
and asset ids. Use scope='chat' to recover this chat's clips and their inputs.
  page = await stimma.library.inventory(["market", "lantern"], markers=["collect"],
      filters={"media_types": ["images"]})
  stimma.state["picks"] = page["items"]
  for row in page["items"]:
      print(row.media_id, row.snippet, row.parent_ids)
For full prompts use search or query. For more ancestry use lineage.""",
        group="library", is_async=True,
    ),
    "library.search": SDKMethodHelp(
        name="library.search",
        signature="await stimma.library.search(query, limit=20, tags=None, *, search_fields='prompt', markers=None, filters=None, offset=0, scope='assets')",
        summary="Literal prompt text search. Pass a list of terms to match any of them in a single call.",
        details="""\
Find existing media before generating or editing. Returns full prompts.
  cats = await stimma.library.search(["cat", "kitten"], markers=["collect"])
Use inventory for shorter rows with markers, sources and total count.""",
        group="library",
        is_async=True,
    ),
    "library.browse": SDKMethodHelp(
        name="library.browse",
        signature="await stimma.library.browse(*, filters=None, query=None, tags=None, limit=20, offset=0, sort_by='created_desc', scope='assets')",
        summary="Browse library media with structured filters.",
        details="""\
Use browse when the user asks for recent items, media types, tags, or other
library filters. Returns a list; query() returns the full page with total/has_more.
Call schema() for fields and matching; options('loras') discovers recorded values.""",
        group="library",
        is_async=True,
    ),
    "library.query": SDKMethodHelp(
        name="library.query",
        signature="await stimma.library.query(filters=None, *, query=None, tags=None, limit=20, offset=0, sort_by='created_desc', random_seed=None, scope='assets')",
        summary="Search metadata with an explicit paginated response.",
        details="Returns items, total, has_more, limit, offset and applied_filters. Filters use strings or {include, exclude, match: contains|exact|glob, mode: any|all}. Call schema() for all fields. scope='media' explicitly searches profile-wide retained intermediates and old revisions as well as current Assets. scope='chat' lists media generated, shown or attached in this chat.",
        group="library", is_async=True,
    ),
    "library.schema": SDKMethodHelp(
        name="library.schema", signature="await stimma.library.schema()",
        summary="Discover filters and lineage semantics.",
        details="Returns supported filters, facets, matching rules, scopes and lineage semantics. Same as library(action='browse_schema').",
        group="library", is_async=True,
    ),
    "library.options": SDKMethodHelp(
        name="library.options", signature="await stimma.library.options(facet, *, filters=None, query=None, limit=25, cursor=None, scope='assets')",
        summary="Discover recorded facet values and counts.",
        details="Facets include models, loras, task_types, direct_tools, tags, markers and folders. Returns items and next_cursor. Counts respect other filters and the current project in Assets scope.",
        group="library", is_async=True,
    ),
    "library.inspect": SDKMethodHelp(
        name="library.inspect", signature="await stimma.library.inspect(media_ids: list[int])",
        summary="Batch metadata/history without copying media files.",
        details="Returns items in requested order, each with status and recorded metadata/history. Deleted, missing and ephemeral IDs return status placeholders. Accepts up to 500 IDs. History snapshots do not necessarily have traversable relational edges.",
        group="library", is_async=True,
    ),
    "library.get": SDKMethodHelp(
        name="library.get",
        signature="await stimma.library.get(media_id: int)",
        summary="Load metadata for one media item.",
        details="""\
Use get when you already know the media ID and need its metadata or workspace
file path. The result supports both dict and attribute access: info["path"]
or info.path.""",
        group="library",
        is_async=True,
    ),
    "library.save": SDKMethodHelp(
        name="library.save",
        signature="await stimma.library.save(item, tags=None, sources=None, inspired_by=None, based_on=None)",
        summary="Save workspace files or generated results to the media library.",
        details="""\
Library save is explicit. `show(..., role="final")` also commits a durable
Asset, while `role="intermediate"` only retains Media in the chat for viewing
(work-in-progress, downloaded reference material).
Use save when the user asks to keep something without presenting it.
`item` accepts a ToolResult, a PIL Image, or a workspace path. What a file was
made from is followed for you: images you open and change with PIL or numpy, and
files made by the SDK, stimma.ffmpeg or a media program in bash. A file
made from one thing shows as an edit of it; made from several, as a new thing
with those as inputs. sources=[media_id, ...] adds any that could not be seen
(the run's output says when a file has none). based_on=media_id names the one
source a file made from several is a changed version of, such as a photo with
a logo added. ToolResults carry their own history.""",
        group="library",
        is_async=True,
    ),
    "library.by_hash": SDKMethodHelp(
        name="library.by_hash",
        signature="await stimma.library.by_hash(file_hash: str)",
        summary="Resolve a content hash to a library item (copied into the workspace).",
        details="""\
Sprite documents (.stimmasprite.json) reference their base image, portrait, and
per-move artifacts as {"media_id", "hash"}. Use the media_id when present; fall
back to by_hash when only the hash survived. Returns the same record as get().""",
        group="library",
        is_async=True,
    ),
    "library.export": SDKMethodHelp(
        name="library.export",
        signature="await stimma.library.export(media_id: int, format: str, **options)",
        summary="Export a sprite for a game engine, or a print or layout as a press-ready PDF.",
        details="""\
Same writers as the Export dialog. Formats: atlas-hash (Phaser/Pixi), atlas-array,
godot, unity, unreal, gamemaker, rpgmaker, defold, libgdx, cocos2d, frames,
grid-sheet, strips, stills, gif, webp, apng, mp4. Options: animations=[...],
directions=[...], trim=, padding=, extrude=, scale=, power_of_two=, background=,
image_format=, walk=, sizes=[...]. Files land in the workspace (zips unpacked
into a folder with manifest.json) and the paths are returned — save them with
library.save(path=...) when the user wants to keep them.
Example:
  paths = await stimma.library.export(sprite.media_id, "godot")

Prints with a physical size and layouts: "print-pdf" is the press-ready PDF to send
to a print shop (Press-ready PDF in the Export dialog): one page at the trim size
plus bleed (bleed= in inches, default 0.125), crop marks (crop_marks=False to
leave them off), RGB. Prints re-render at dpi=300 (or 600) and draw their own
bleed. Image Editor versions keep their saved resolution (omit dpi) and need
the original frame. Use bleed=0 if edits reach the edge. A layout stays vector and its bleed repeats its edge. Warnings about text near the trim or art that stops at the trim are
printed; fix the program and export again.
  [pdf] = await stimma.library.export(card_media_id, "print-pdf")""",
        group="library",
        is_async=True,
    ),
    "library.lineage": SDKMethodHelp(
        name="library.lineage",
        signature="await stimma.library.lineage(media_id=None, *, media_ids=None, direction='parents', relationship='derived', filters=None, limit=20, offset=0)",
        summary="Traverse provenance edges, preserving source/output pairs.",
        details="""\
parents/children follow one hop; ancestors/descendants recursively follow recorded
edges, including retained intermediates. relationship is derived, inspired or all.
Returns roots, edges, endpoint items, total and has_more. Each edge carries
root_media_id, source_media_id, output_media_id, task_type, relationship_type,
source_order and input_role when recorded. Filters select reached endpoints
without pruning intermediate traversal. Use inspect() for full history snapshots.""",
        group="library",
        is_async=True,
    ),
    "library.generation_params": SDKMethodHelp(
        name="library.generation_params",
        signature="await stimma.library.generation_params(media_id: int)",
        summary="Get reusable generation parameters for an existing media item.",
        details="""\
Use this before regenerating, remixing, or making controlled variations from an
existing generated item.""",
        group="library",
        is_async=True,
    ),
    "library.regenerate": SDKMethodHelp(
        name="library.regenerate",
        signature="await stimma.library.regenerate(media_id: int, **overrides)",
        summary="Regenerate an item with optional parameter overrides.",
        details="""\
Use this when the user asks for another version of an existing generated image
and wants to preserve most of its original generation setup.""",
        group="library",
        is_async=True,
    ),
    "progress": SDKMethodHelp(
        name="progress",
        signature="stimma.progress(iterable, *, desc=None)",
        summary="Wrap loops so progress appears in the chat UI.",
        details="""\
Use progress for long loops that produce visible stages for the user.""",
        group="core",
        is_async=False,
    ),
    "batch": SDKMethodHelp(
        name="batch",
        signature="with stimma.batch(title, *, total: int):",
        summary="One result card with `total` slots for calls made inside: a loop or workers over a known count.",
        details="""\
A gather over the list does this by itself. Wrap a loop (each step built on
the last) or workers in batch so the card and the progress bar show
"4 of 10"; without it they can only count what has started.""",
        group="core",
        is_async=False,
    ),
    "stream": SDKMethodHelp(
        name="stream",
        signature="with stimma.stream(title):",
        summary="One result card for open-ended generation (\"until I say stop\"): results stream in, no count.",
        details="""\
Wrap the workers of a run that keeps going. Size them with
`await stimma.tasks.workers(tool)` and show each result with the stream's title.""",
        group="core",
        is_async=False,
    ),
    "tasks.run_time": SDKMethodHelp(
        name="tasks.run_time",
        signature="await stimma.tasks.run_time(tool, recent=20, **settings) -> dict",
        summary="How long one call of a tool takes on this install, from its recent runs.",
        details="""\
Pass the settings you plan as keywords, e.g. run_time(tool, duration=5,
width=960, height=544), and the figures come from recent runs with those
settings. Returns typical_s (median seconds per call), fastest_s, slowest_s,
runs and recent (each run's seconds with its duration/frames/width/height,
newest first). When no recent run matched, matched_settings is False, the
figures cover all its recent runs and note says so: scale from the settings in
recent. Use it to state a cost before long work: independent calls take about
ceil(calls / capacity(tool)) waves of typical_s each; calls that wait on
earlier ones add their own run times, and queueing and model loads add more.
With no history typical_s is None and note says so; say the time is unknown
until the first call finishes. Sits with stimma.tasks.capacity(tool) (calls
that run at once) and stimma.tasks.workers(tool) (workers that keep its GPUs
busy).""",
        group="core",
        is_async=True,
    ),
    "detect_faces": SDKMethodHelp(
        name="detect_faces",
        signature="await stimma.detect_faces(target) -> list[dict]",
        summary="Faces in an image, with identity embeddings: id, bbox, area, confidence, embedding.",
        details="""\
target is a media id or a workspace image path. The result is always final:
an image that hasn't been scanned yet, such as one generated a moment ago,
is scanned during the call, so there is nothing to poll or retry. []
means no faces were found, or the media isn't an image or video. For a
batch, use asyncio.gather. A video is judged by its first frame.

Faces come most confident first. bbox is x, y, width, height as fractions
of the image; area is width*height, so the largest area is usually the
subject. embedding is the identity vector. id is None for faces that aren't
in the library's index, such as those from a path; pass the whole entry to
face_similarity and it works either way.

Example — crop the main face:
  faces = await stimma.detect_faces(42)
  main = max(faces, key=lambda f: f["area"])""",
        group="similarity",
        is_async=True,
    ),
    "transcript": SDKMethodHelp(
        name="transcript",
        signature="await stimma.transcript(target) -> dict",
        summary="What is said in audio or video, with a start and end for each word.",
        details="""\
target is a media id or a workspace audio or video path. The result is
always final: something nobody has listened to yet, such as a voice made a
moment ago, is listened to during the call, so there is nothing to poll or
retry. The first use on a computer can take minutes, while it downloads
what it needs. For a batch, use asyncio.gather.

Returns {"state", "text", "words", "words_from"}.
  state       "words"    somebody speaks (or sings)
              "none"     nobody does, or it isn't audio or video
              "unclear"  there is a voice, but it can't be made out, usually
                         because of its language. European languages are
                         understood, most others are not and may also come
                         back as "none".
  words       in order, each {"text", "start", "end", "sure", "time_sure"},
              in seconds of the file. sure is 0 to 1 for the word itself. A
              low one is often a name: check it before putting it on screen.
              Starts are mostly right to within a frame of video. time_sure
              is False where the time may be off, so don't cut on that word.
  words_from  "text" for a voice made from a text: its words are exactly
              that text and only the times come from the sound. Otherwise
              "sound".

Example: cut a clip right before a word:
  said = await stimma.transcript(42)
  at = next(w["start"] for w in said["words"] if w["text"].startswith("kiln"))""",
        group="core",
        is_async=True,
    ),
    "face_similarity": SDKMethodHelp(
        name="face_similarity",
        signature="await stimma.face_similarity(a, b) -> dict",
        summary="Is this the same person? Identity similarity between two faces.",
        details="""\
a and b are each a media id, a face (an entry from detect_faces or
find_faces_like, or {"face_id": n}), or a workspace image path. A media id
uses its largest face, and is scanned during the call if it hasn't been
yet. A path is analyzed on the fly and is not added to the library. Returns {"similarity", "a", "b"}, where a and b say which face
was compared (face_id, bbox, area). If a side has no face, similarity is
None and "error" says which.

Face similarity measures identity and ignores pose, lighting, clothes and
background. For "same scene / style / near-duplicate" use clip_similarity.

Rough guidance, measured on public portraits (cosine, -1..1). Use these as
starting points and check borderline cases with view_image:
  different people         usually below 0.2 (max seen 0.20)
  same person, other photo median about 0.63; 94% above 0.35
  same photo, recropped    above 0.9
Treat above 0.35 as likely the same person and above 0.5 as confident.
Profile views, heavy stylisation and tiny faces score lower.""",
        group="similarity",
        is_async=True,
    ),
    "find_faces_like": SDKMethodHelp(
        name="find_faces_like",
        signature="await stimma.find_faces_like(ref, *, limit=50, min_similarity=None) -> dict",
        summary="Find library shots of the same person as ref (a media id, face, or path).",
        details="""\
Searches every indexed face in the library (live library items only, not
trash or intermediate results) and returns {"reference", "matches",
"min_similarity", "total_compared"}. Each match has media_id, face_id,
similarity, bbox and area, best face per image, highest first. The
reference image itself is left out. ref is interpreted as in
face_similarity. Recent images that haven't been scanned yet are scanned
first; if the library has more than that, "not_searched" says how many
images were left out.

min_similarity defaults to the library's face-match setting (0.55 unless
the user changed it), which favors precision. Pass about 0.35 to catch
more varied shots of the person; different people rarely score above 0.2.
If ref has no face the result has no matches and an "error".""",
        group="similarity",
        is_async=True,
    ),
    "clip_embedding": SDKMethodHelp(
        name="clip_embedding",
        signature="await stimma.clip_embedding(target) -> dict",
        summary="CLIP vector for a media id, workspace image path, or text.",
        details="""\
Returns {"embedding": [floats], "dim", "model"} plus what was embedded
(media_id, path or text). Library media uses its stored vector, waiting up
to 60s if indexing hasn't reached it. A string is treated as a workspace
path when it names an image file, otherwise as text. Images and text share
one space, so a text vector can be compared with image vectors.
Use this for your own math; for comparisons, clip_similarity,
find_similar and pairwise_similarity are simpler.""",
        group="similarity",
        is_async=True,
    ),
    "clip_similarity": SDKMethodHelp(
        name="clip_similarity",
        signature="await stimma.clip_similarity(a, b) -> dict",
        summary="Visual/semantic similarity between two images or texts (CLIP cosine).",
        details="""\
a and b are any mix of media ids, workspace image paths and text. Returns
{"similarity", "a", "b"}.

CLIP measures what an image looks like and depicts: same scene, same
style, same subject matter, near-duplicates. It does not tell people apart
reliably; for "same person?" use face_similarity.

Rough guidance for image-to-image, measured on public photos (cosine):
  near-duplicate (recrop, resize, re-encode)  above 0.95
  same subject in a different photo           about 0.85-0.95
  different people, same kind of shot         about 0.6-0.8
Text-to-image scores sit much lower: about 0.2-0.3 for a good match.""",
        group="similarity",
        is_async=True,
    ),
    "find_similar": SDKMethodHelp(
        name="find_similar",
        signature="await stimma.find_similar(ref, *, limit=50, min_similarity=None) -> dict",
        summary="Find visually or semantically similar library images (by image or text).",
        details="""\
The same search as the library's "find similar". ref is a media id, a
workspace image path, or text. Searches live library items only (not
trash or intermediate results) and returns {"reference", "matches",
"min_similarity", "total_compared"}; each match has media_id and
similarity, highest first. The reference image itself is left out.

min_similarity defaults to the library's settings: 0.75 for an image
reference, 0.225 for text. Pass a lower value to see more; pass a higher
one (about 0.95) to find near-duplicates. Items still being indexed are
not searched yet.""",
        group="similarity",
        is_async=True,
    ),
    "pairwise_similarity": SDKMethodHelp(
        name="pairwise_similarity",
        signature='await stimma.pairwise_similarity(targets, *, kind="clip") -> dict',
        summary="N×N similarity matrix for checking a set for duplicates or repeats.",
        details="""\
targets is a list of up to 64 media ids, workspace paths (including crops
you made), texts (clip only) or faces (face only). kind="clip" compares
look and content; kind="face" compares identity using each target's
largest face. Returns {"kind", "targets", "matrix"}; matrix[i][j] is the
cosine between targets i and j, with None where a target had no face.

Use it for dataset checks: near-duplicates (clip above about 0.95),
repeated backgrounds or framing (run clip on background crops), or
confirming a character stays the same person (face above about 0.35).

  sims = await stimma.pairwise_similarity(paths)
  dupes = [(i, j) for i in range(len(paths)) for j in range(i + 1, len(paths))
           if sims["matrix"][i][j] > 0.95]""",
        group="similarity",
        is_async=True,
    ),
    "adjust": SDKMethodHelp(
        name="adjust",
        signature="stimma.adjust(image, **edits)",
        summary="Apply simple local image edits such as filters and levels.",
        details="""\
Use this for local image adjustments in PIL/numpy workflows rather than calling a
generation provider.""",
        group="image",
        is_async=False,
    ),
    "export_layout_html": SDKMethodHelp(
        name="export_layout_html",
        signature="await stimma.export_layout_html(layout, *, out) -> Path",
        summary="Export editable application HTML with bundled fonts and images embedded.",
        details="""Accepts a layout media id or workspace .stimmalayout bundle path. Uses the
app's HTML exporter and preserves the authored canvas and print CSS. Export to a
workspace filename, then include that returned path in the package. Raw source
HTML can still reference workspace assets that won't exist in the recipient's ZIP.
Example: source = await stimma.export_layout_html(layout_id, out="care-card.html")
pkg.add_file(source)""",
        group="image",
        is_async=True,
    ),
    "search_options": SDKMethodHelp(
        name="search_options",
        signature='await stimma.search_options(tool, parameter, query="", limit=100) -> list[dict]',
        summary="Look up the values a searchable tool parameter accepts, such as a voice.",
        details="""\
For parameters whose docstring in .stimma/tools says to search. `tool` is the
imported tool function or its tool id. Each result has `value` (what to pass)
and `label`, usually with a `description`. An empty query lists the first options.

Example:
  for v in await stimma.search_options(tts, "voice", "female american"):
      print(v["value"], v["label"], v.get("description"))""",
        group="core",
        is_async=True,
    ),
    "rasterize_svg": SDKMethodHelp(
        name="rasterize_svg",
        signature="await stimma.rasterize_svg(svg, *, width=None, height=None, out=None) -> Image | Path",
        summary="Render an SVG to pixels with the app's real browser engine.",
        details="""\
`svg` is a workspace path or SVG markup. Returns a PIL Image at exactly the
requested size (or the written path when `out` is given). Size defaults to the
document's own; pass one of width/height and the other follows the aspect ratio.
Warns on stdout if the document renders completely empty.

This is the same renderer behind thumbnails, view_image, PNG export and the
icon bundles. Do not shell out to rsvg-convert, inkscape or magick instead:
they are not installed on users' machines, and where they are they rasterize
differently from what the app ships — so you would be checking your work
against something other than the deliverable.

Example — check a mark at icon size:
  small = await stimma.rasterize_svg("mark.svg", width=16)
  print(small.size, small.getbbox())""",
        group="image",
        is_async=True,
    ),
    "rasterize_layout": SDKMethodHelp(
        name="rasterize_layout",
        signature="await stimma.rasterize_layout(layout, *, out=None, dpi=None) -> Image | Path",
        summary="Export an existing editable layout as a PNG at its authored canvas size.",
        details="""\
`layout` is a workspace .stimmalayout bundle path or library media id returned
by create_layout. Uses the app's existing browser renderer and bundled assets.
Returns a PIL Image, or the written PNG path when `out` is given. Preserves
the declared canvas width and height (measured height for auto-height layouts).
For print, author at 96 CSS pixels per inch and pass dpi=300 to render directly
at 300/96 times that canvas, with PNG density metadata. This preserves source
typography and print CSS; do not enlarge the HTML's fonts or spacing for DPI.
dpi accepts 10–384; total render pixel limits still apply. Without dpi, the
export has exactly the authored pixel dimensions.
Keep the editable bundle/source alongside the PNG in a delivery. Do not search
internal caches for rendered files or install another renderer.

Example:
  png = await stimma.rasterize_layout(42, out="applications/launch.png")
  print_png = await stimma.rasterize_layout(43, out="applications/card.png", dpi=300)""",
        group="image",
        is_async=True,
    ),
    "join_video": SDKMethodHelp(
        name="join_video",
        signature='await stimma.join_video(segments, out="joined.mp4") -> dict',
        summary="Trim and concatenate matching video clips while preserving reusable companion state.",
        details="""Each segment is a path, ToolResult, or a record with media_id/path and integer
trim_head, trim_tail and overlap frame counts. Overlap is removed from the head.
Frame rates and dimensions must match. This performs no grading, resampling,
crossfade or audio mixing. It verifies the final frame count and writes a bound
companion manifest that ordinary library.save/show imports automatically.
The report has out, frames, fps, segments and companion count. Use seamkit for
join inspection and repair; preserve_state=True selects this assembly path.

Example:
  report = await stimma.join_video([{"media_id": 42}, {"media_id": 43, "overlap": 39}], "long.mp4")
  saved = await stimma.library.save(report["out"])""",
        group="image",
        is_async=True,
    ),
    "ffmpeg": SDKMethodHelp(
        name="ffmpeg",
        signature="await stimma.ffmpeg(*args, timeout=600.0, check=True) -> AVToolResult",
        summary="Run ffmpeg in the chat workspace (concat, trim, remux, extract frames).",
        details="""\
Runs ffmpeg with the workspace as cwd. Paths must stay inside the chat
workspace (or shared project workspace); use workspace-relative paths.
Args can be flat strings, a single list, or one command string. Raises
RuntimeError with ffmpeg's stderr on nonzero exit unless check=False.

Example — concatenate two clips losslessly:
  open("list.txt", "w").write("file 'a.mp4'\\nfile 'b.mp4'\\n")
  await stimma.ffmpeg("-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
                      "-c", "copy", "joined.mp4")
  saved = await stimma.library.save("joined.mp4")""",
        group="image",
        is_async=True,
    ),
    "ffprobe": SDKMethodHelp(
        name="ffprobe",
        signature="await stimma.ffprobe(*args, timeout=120.0, check=True) -> AVToolResult",
        summary="Inspect media files with ffprobe (duration, streams, fps).",
        details="""\
Same workspace rules as stimma.ffmpeg. The result's .stdout holds ffprobe's
output.

Example:
  r = await stimma.ffprobe("-v", "error", "-show_entries", "format=duration",
                           "-of", "json", "clip.mp4")
  print(r.stdout)""",
        group="image",
        is_async=True,
    ),
    "record_sources": SDKMethodHelp(
        name="record_sources",
        signature="await stimma.record_sources(out, inputs, based_on=None) -> list[int]",
        summary="Note which inputs a workspace file was made from, so saving it keeps that history.",
        details="""\
Images opened and saved with PIL or numpy, and files made by the SDK,
stimma.ffmpeg or a media program in bash, already know their sources. Call this
for a file built some other way (raw frames or bytes, your own encoder, a Python
script run in bash). It also completes an item already saved from out. inputs is an ordered list of workspace
paths, ToolResults or media ids; a path counts as its library item, or as the
sources already noted for it. Showing or saving out then lists them in its
history. based_on names the one input out is a changed version of, when there
are several. Returns the media ids noted.""",
        group="image",
        is_async=True,
    ),
    "filters": SDKMethodHelp(
        name="filters",
        signature="stimma.filters -> list[str]",
        summary="List available filter preset names for stimma.adjust(filter=...).",
        details="""\
Example:
  print(stimma.filters)""",
        group="image",
        is_async=False,
    ),
    "draw.preview": SDKMethodHelp(
        name="draw.preview",
        signature="await stimma.draw.preview(file, props=None, *, seed=None, t=None, width=None, height=None, dpi=None, long_edge=None, region=None, only=None, out=None, fonts=None, bleed=None) -> DrawResult",
        summary="Fast draft render of a workspace .py print program to a workspace PNG (does not save to library).",
        details="""\
Writes a fast preview PNG (default 768px long edge) for visual inspection with view_image.
Does NOT save a library item or attach source.

Workflow:
  1. Write a .py program file with write_file (import doodla as dd; @dd.program(...)).
  2. Call r = await stimma.draw.preview("poster.py", props={"title": "SPRING"}).
  3. Inspect r.path with view_image and check r.facts / r.warnings.
  4. Iterate with edit_file + preview until it looks right, then call stimma.draw.render(...).

Do not import doodla inside run_code or pass inline code strings — always pass a workspace .py path.
Specify "file.py:func_name" when a file defines multiple @dd.program functions.

For lettering on colored or textured surfaces, check contrast against the actual
background in the preview. Aim for at least 4.5:1 for dialogue or 3:1 for large
bold signs. Darken or lighten the lettering or add a contrasting backing.
See stimma.draw.fonts() for comic and multilingual faces.

Pieces that get printed and cut (cards, invitations, flyers, posters with a physical
size) need a bleed: draw backgrounds and anything meant to run off the edge over
p.bleed_box, not the trim (p.background() already covers it), and keep text and
key art inside p.safe_box, 0.125 in inside the trim. bleed=True previews the
press-ready render: the picture grows by 0.125 in on each side, and
r.facts["print"] lists text closer to the trim than that and edges where the art
stops at the trim (r.warnings says the same). The press-ready PDF comes
from stimma.library.export(media_id, "print-pdf") once the print is saved.""",
        group="draw",
        is_async=True,
    ),
    "draw.render": SDKMethodHelp(
        name="draw.render",
        signature="await stimma.draw.render(file, props=None, *, seed=None, t=None, width=None, height=None, dpi=None, long_edge=None, fonts=None, tags=None, palettes=None) -> DrawResult",
        summary="Render a workspace .py print program and save it to the library with reproducible source attached.",
        details="""\
Renders the program in an isolated sandbox (default 150 DPI for physical sizes like 5in×7in,
or 1280px long edge for unitless canvases), saves the PNG to the library, pins all referenced
input media and custom fonts, and attaches the reproducible source bundle so users can later
export at any production DPI (e.g. 300/600 DPI) or scale.

Returns a DrawResult (a ToolResult with .media_id, .path, .width, .height, .facts, .warnings,
.dpi, .document_size, .physical, .props_schema). Pass it directly to stimma.show(r, role="final")
or stimma.show(r, role="final", revises=asset_id).

Image props annotated with dd.Image (or list[dd.Image]) accept a library media_id, ToolResult,
or workspace image path.

People can change the props themselves under Controls, next to the picture. palettes=
gives them named color choices for this image: a list of up to 12
{"name": "Dusk", "colors": {"sky": "#1d2b53", "ink": "#ffccaa"}}, keyed by the program's
dd.Color prop names (names up to 40 characters). Start from stimma.draw.palette_ideas().""",
        group="draw",
        is_async=True,
    ),
    "draw.rerender": SDKMethodHelp(
        name="draw.rerender",
        signature="await stimma.draw.rerender(target=None, props=None, *, asset_id=None, seed=None, t=None, width=None, height=None, dpi=None, long_edge=None, tags=None, palettes=None) -> DrawResult",
        summary="Re-render an existing print with updated props (merged onto stored props) or resolution.",
        details="""\
Loads the stored program, pinned input media, and custom fonts from an existing print
(pass a media_id / ToolResult as target, or pass asset_id=<id> explicitly to target an asset's
current revision), merges any props overrides onto the recorded props, renders a fresh PNG, and
saves a new media item with its source bundle and lineage. The image's named palettes carry
forward unless you pass palettes= (same shape as stimma.draw.render; [] removes them).
Follow with stimma.show(r, role="final", revises=asset_id) to publish a new revision.""",
        group="draw",
        is_async=True,
    ),
    "draw.fetch": SDKMethodHelp(
        name="draw.fetch",
        signature="await stimma.draw.fetch(target=None, dest=None, *, asset_id=None) -> dict",
        summary="Extract an existing print's .py program (and stored props/metadata) into the workspace for editing.",
        details="""\
Pass a media_id / ToolResult as target, or asset_id=<id> explicitly to target an asset's current
revision. Writes the stored .py source to `dest` (or its original filename) in the workspace and returns:
  {"path", "media_id", "program_name", "props", "props_schema", "seed", "t", "document_size", "physical", "default_dpi",
   "palettes", "palette"}.
palettes are the named color choices saved with the image; palette is the palette a person picked
when they saved this version, as {"name", "colors": [hex]}, or None.
Edit the file with edit_file, preview with stimma.draw.preview(...), render with stimma.draw.render(...),
and show with revises=asset_id.""",
        group="draw",
        is_async=True,
    ),
    "draw.palette_ideas": SDKMethodHelp(
        name="draw.palette_ideas",
        signature="stimma.draw.palette_ideas(colors=3, count=8) -> list[dict]",
        summary="Random color palettes of exactly `colors` colors from the installed palette library.",
        details="""\
Returns up to `count` palettes as {"name", "colors": ["#rrggbb", ...], "color_names"?}, drawn at
random each call, so starting colors come from tested combinations rather than habit. Weigh
them against what the person asked for, then assign colors to the program's dd.Color props.
Returns [] when no installed stimpack provides palettes. Sync call — no await needed.""",
        group="draw",
        is_async=False,
    ),
    "draw.fonts": SDKMethodHelp(
        name="draw.fonts",
        signature="stimma.draw.fonts() -> list[dict]",
        summary="List bundled font families available to print programs.",
        details="""\
Returns a list of {"family", "styles", "source"} dicts for all fonts preloaded in the
print renderer. Try Patrick Hand for comic dialogue, Bangers for signs, Zen Maru
Gothic for Japanese and Jua for Korean. Set lang="ja" or "ko" as appropriate.
For a chat font attachment, pass fonts=["attachments/example.ttf"] with the
actual workspace path to both preview and render, then use its family name.
Sync call — no await needed.""",
        group="draw",
        is_async=False,
    ),
    "draw.help": SDKMethodHelp(
        name="draw.help",
        signature="stimma.draw.help(topic: str | None = None) -> str",
        summary="Browse drawing operations, families, exact parameter names, defaults, and examples.",
        details="""\
Look up drawing operations before writing or tuning a .py program — never
guess parameter names or write probe scripts to inspect signatures.

  print(stimma.draw.help())              # index of all operation families
  print(stimma.draw.help("smoke"))       # full docs, params, examples, and related ops
  print(stimma.draw.help("smoke_area"))  # constructor docs for field-based smoke sources
  print(stimma.draw.help("growth"))      # all operations in the growth family

Sync call — no await needed.""",
        group="draw",
        is_async=False,
    ),
}


# Topics that explain a way of working rather than one method.
_GUIDES = frozenset({"long-work", "writing-skills"})

_GROUP_ORDER = ["core", "display", "draw", "library", "contact_sheets", "packages", "image", "similarity"]
_GROUP_LABELS = {
    "core": "Core",
    "display": "Display",
    "draw": "Draw (prints)",
    "library": "Library",
    "contact_sheets": "Contact sheets",
    "packages": "Packages",
    "image": "Image",
    "similarity": "Similarity",
}
_GROUP_DESCRIPTIONS = {
    "core": "state across calls, recall past output, generated tools, parallel batches, progress, run times, "
            "shared project paths, transcript (what is said in audio and video)",
    "display": "show, show_grid",
    "draw": "preview, render, rerender, fetch, palette_ideas, fonts, help for prints (.py programs)",
    "library": "inventory (shortlist with sources), search, browse, get, by_hash, save, export, lineage, regeneration",
    "contact_sheets": "present work for review in the chat's panel and read the user's review",
    "packages": "assemble, preview, edit and save deliverable packages",
    "image": "adjust, filters, rasterize, ffmpeg",
    "similarity": "faces and CLIP: detect_faces, same-person search, similar images, pairwise matrices",
}


def get_sdk_overview() -> str:
    """What ``stimma.help()`` prints: the method groups and the guides."""
    lines = ["stimma SDK - available method groups:", ""]
    for group in _GROUP_ORDER:
        label = _GROUP_LABELS[group]
        desc = _GROUP_DESCRIPTIONS.get(group, "")
        lines.append(f"  {label} - {desc}")
    lines.append("")
    lines.append('stimma.help("<group>") lists a group\'s methods; stimma.help("<method>") gives full docs, '
                 'e.g. stimma.help("library.save").')
    lines.append('Guides: stimma.help("long-work"), stimma.help("writing-skills").')
    return "\n".join(lines)


def get_sdk_group_help(group: str, methods: list[SDKMethodHelp]) -> str:
    """Method names, signatures, and summaries for a group."""
    label = _GROUP_LABELS.get(group, group)
    lines = [f"{label} methods:", ""]
    for method in methods:
        if method.name in _GUIDES:
            lines.append(f'  Guide: stimma.help("{method.name}")')
        else:
            lines.append(f"  {method.signature}{' (async)' if method.is_async else ' (sync)'}")
        lines.append(f"    {method.summary}")
    lines.append("")
    lines.append(f'stimma.help("<method>") gives details, e.g. stimma.help("{methods[-1].name}").')
    return "\n".join(lines)


def get_sdk_method_help(name: str) -> str:
    """Return help for a method, guide, group, or namespace prefix."""
    name = str(name).strip().removeprefix("stimma.").removesuffix("()")
    if name.lower().replace("_", "-") in _GUIDES:
        guide = SDK_HELP[name.lower().replace("_", "-")]
        return f"{guide.signature}\n\n{guide.details}"
    if name in SDK_HELP:
        method = SDK_HELP[name]
        return f"{method.signature}\n\n{method.details}"

    name_lower = name.lower()
    group_methods = [method for method in SDK_HELP.values() if method.group == name_lower]
    if group_methods:
        return get_sdk_group_help(name_lower, group_methods)

    prefix_methods = [method for method in SDK_HELP.values() if method.name.startswith(name + ".")]
    if prefix_methods:
        return get_sdk_group_help(prefix_methods[0].group, prefix_methods)

    groups = ", ".join(_GROUP_ORDER)
    methods = ", ".join(sorted(SDK_HELP))
    return f"Unknown SDK help topic: {name}. Groups: {groups}. Methods: {methods}"


def help_pages() -> dict[str, str]:
    """The manual as files for ``.stimma/help/``: one per guide and one per method group."""
    pages = {f"{name}.md": f"# {SDK_HELP[name].signature}\n\n{SDK_HELP[name].details}\n" for name in sorted(_GUIDES)}
    for group in _GROUP_ORDER:
        methods = [m for m in SDK_HELP.values() if m.group == group and m.name not in _GUIDES]
        body = "\n\n".join(f"## {m.name}\n\n{m.signature}\n\n{m.summary}\n\n{m.details}" for m in methods)
        pages[f"{group.replace('_', '-')}.md"] = f"# stimma: {_GROUP_LABELS[group]}, in run_code\n\n{body}\n"
    return pages


def get_sdk_quick_ref() -> str:
    """The short reminder appended to run_code errors for self-correction."""
    return """\
In run_code / run_file:
  Generation tools: from stimma.tools.<category> import <name>, with the real name from .stimma/tools/<category>/;
    r = await <name>(prompt="...") returns a ToolResult (r.media_id, r.path, r.seed).
  Display: stimma.show(r, role="final") for results, "intermediate" for viewing only (sync).
  Everything else: .stimma/help/ has the SDK's manual by topic; print(stimma.help("draw.preview")) gives one call.
  Agent tools such as create_layout, bash, view_image, ask_user, browse_web and skill are called outside run_code."""


# Experimental video timeline (productions/SEAMS.md): mentions stimma.video only while it is switched on.
from productions.help import gate_sdk_help  # noqa: E402
get_sdk_quick_ref, get_sdk_method_help, get_sdk_overview = gate_sdk_help(get_sdk_quick_ref, get_sdk_method_help, get_sdk_overview)
