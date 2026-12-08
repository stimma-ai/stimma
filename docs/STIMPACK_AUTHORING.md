# Stimpack Authoring Guide

The canonical reference for building Stimma stimpacks. Written for humans and
for coding agents — if an agent is building a stimpack for you, point it at
this file (or at https://docs.stimma.ai/stimpacks/creating/ for the hosted
version).

> **For coding agents — paste this to get started:**
>
> Build a Stimma stimpack: a directory with a thin `stimpack.json` manifest
> (`{"name", "display_name", "description", "version", "format": 1, "author",
> "tags"}`) and one skill per folder under `skills/<slug>/SKILL.md`. Each
> SKILL.md has YAML frontmatter (`name`, `display_name`, `description`, `tags`,
> optional `environments:` — `chat`/`flow` booleans, `tool` either `true` or
> `{task_types: [...]}`; omit the block for chat-only — and optional
> `provides:` listing Python modules in a sibling `lib/` dir) followed by a
> markdown body of instructions written like a brief to a capable assistant.
> Validate with `stimma stimpacks validate <pack-dir>`, live-test with
> `stimma stimpacks dev <parent-dir>` (skills reload on edit, no reinstall),
> and ship as a zip of the pack directory. Full spec:
> `docs/STIMPACK_AUTHORING.md` in the stimma repo.

## Concepts

- A **stimpack** is the installable *container* — the unit of browse, install,
  trust, and update. It holds one or more skills today, and is designed to
  carry other typed content later (assets, tools, flows).
- A **skill** is one targeted agent capability: a markdown instruction document
  (plus optional Python) the agent loads into context on demand. The agent
  discovers and invokes skills *flat*, addressed as `<pack>/<skill-slug>`
  (e.g. `stimma-essentials/variations`).
- Skills are **not** required for basic operation — the agent works fine with
  none installed. A skill earns its place by making the agent better at one
  category of work.

## Container format

```
my-stimpack/
    stimpack.json            # pack identity — thin, see below
    skills/                  # one skill per folder
        my-skill/
            SKILL.md         # frontmatter + markdown body
            lib/             # optional bundled Python for this skill
        another-skill/
            SKILL.md
    example.png              # companion files are allowed and preserved
```

### `stimpack.json` (the manifest)

```json
{
  "name": "my-stimpack",
  "display_name": "My Stimpack",
  "description": "One-line description shown on the pack card",
  "version": "1",
  "format": 1,
  "author": "user",
  "tags": ["relevant", "tags"]
}
```

The manifest is deliberately **thin**: pack identity only. Skills are
*discovered* by scanning `skills/*/SKILL.md` — they are not declared in the
manifest — and each skill is self-describing via its own frontmatter, so its
targeting travels with it.

| Field | Required | Notes |
|-------|----------|-------|
| `name` | yes | Kebab-case, globally unique on the marketplace |
| `display_name` | yes | Human-facing name |
| `description` | yes | One-liner for the pack card |
| `version` | yes | Content version (string); the marketplace assigns its own integer publish versions |
| `format` | no | **Container-format version** (integer, default `1`). Loaders warn on packs newer than they support and load best-effort. Always write `1` today. |
| `author` | yes | `user`, `agent`, or `system` (first-party) |
| `tags` | no | Discovery/categorization |
| `resources` | no | Declares a root-level `skill` resource for single-skill packs (see below). Reserved for future declared resource types. |

### Extensibility contract

This is a container format; extend it without breaking old loaders:

- **New content types get their own typed root** (like `skills/` and
  `recipes/`) and/or a `resources` declaration. `skill` and `recipe` are
  wired; the loader also recognizes `tool`, `flow`, `asset`, `model`, and
  `flow_guidance` resource types with stub landers — they parse today and
  activate when wired.
- **Unknown manifest fields, frontmatter keys, and resource types are
  ignored** (with a warning), never fatal.
- **Incompatible changes bump `format`.** An old app loads a newer pack
  best-effort and logs a warning telling the user to update.

### Single-skill layout

A pack may instead be a bare root `SKILL.md` (with or without a manifest) —
this is what the in-app editor and filesystem authoring use.
It loads as a one-skill pack. Invoke skills by their qualified name or unique
bare slug; a pack name is not an alias for a differently named skill. If both a
root `SKILL.md` and a `skills/` directory exist, `skills/` wins and the root
file is ignored. New multi-skill packs should always use `skills/`.

## SKILL.md

```yaml
---
name: product-photo
display_name: Product Photography
description: Consistent product shots on white backgrounds with soft lighting
author: user
tags: [photography, ecommerce]
environments:
  chat: true
  flow: true
  tool:
    task_types: [text-to-image, image-to-image]
provides:
  - product_photo_utils
---

# Product Photography

Generate product images with studio lighting, white cyclorama background,
and soft shadow. Frame the product centered with 15-20% padding...
```

| Field | Required | Notes |
|-------|----------|-------|
| `name` | yes | Kebab-case; should match the folder slug |
| `display_name` | yes | Shown in skill lists and "Activated skill" indicators |
| `description` | yes | **This is how the agent decides to invoke the skill.** One specific sentence. |
| `author` | yes | `system` (first-party), `user` (edited), or `agent` (auto-created) |
| `tags` | no | |
| `environments` | no | Targeting — see below |
| `provides` | no | Python modules bundled in this skill's `lib/`. Shows as `(imports: ...)` in the skills reminder |

### Targeting (`environments`)

Skills opt into the surfaces where they apply:

- `chat` (boolean) — the main agent conversation. The agent invokes by
  judgment from the description; users can also activate manually from the
  skills menu on the chat input.
- `flow` (boolean) — the flow-building assistant. Strict opt-in: irrelevant
  skills actively hurt flow builds, so only opt in if the skill helps *author
  workflows*.
- `tool` — the assistant on tool screens. `true` for every tool, or
  `{ task_types: [text-to-image, ...] }` to scope it. Tool-surface skills
  **auto-activate** on matching tools; there is no invoke judgment here, so
  the eligibility scope is the relevance gate. The object form is the general
  "narrow it" slot (future keys, e.g. specific tool ids, add no format break).

**Absent key = not offered there. Absent block = chat only** — the right
default for most skills.

### Writing the body

The body is what lands in the agent's context on invoke. Write it like a brief
to a capable assistant who knows Stimma's tools but not your preferences:

- Lead with a one-line summary of what the skill does
- **Teach principles, not rigid steps** — the agent adapts principles;
  procedures break when anything varies
- **Be specific where it matters** — exact values, parameter ranges, model
  preferences
- One minimal example beats several variations; reference the current runtime
  surface by name (`.stimma.tools` imports, `asyncio.gather()`, etc.)
- Keep it focused — one primary workflow per skill; every token rides the
  conversation after invoke

## Skills with Python code (`lib/`)

A skill may bundle Python in its own `lib/` directory:

1. Put modules in `lib/` inside the **skill's** folder
2. Declare them in the skill's frontmatter via `provides: [module_name]`
3. While the skill is active, agent code in `run_code` can `import module_name`

The `lib/` directory acts as a package root: each top-level directory with
`__init__.py` (or top-level `.py` file) becomes an importable module.

```
skills/
    color-math/
        SKILL.md              # provides: [color_math]
        lib/
            color_math/       # <- importable as `color_math`
                __init__.py
                conversions.py
```

Rules:

- **Skill code is trusted** — it runs via real `importlib`, not inside the
  sandbox, with the same access as any installed Python package.
- **Dependencies**: numpy, PIL, and anything else installed in the backend
  environment are importable — including packages like scipy that arrive as
  transitive dependencies of other backend packages, though those aren't
  guaranteed to stick around across versions. This is separate from
  `run_code`'s sandboxed allow-list (a fixed module set that does **not**
  include scipy); `lib/` code runs unsandboxed via real `importlib` and isn't
  bound by that list. Skills cannot import other skills' modules.
- **Data files**: load with `Path(__file__).parent / "data" / "file.json"`.
- **Module names must not collide** with built-in allowed modules (json,
  numpy, PIL, math, ...) or with modules from other active skills — collisions
  are skipped with a warning (first wins).
- **Async is fine** — agent code can `await` your functions.
- **Document the API in the SKILL.md body** — exact import statements,
  function signatures, expected shapes/dtypes/ranges, one complete usage
  example. The markdown *is* the documentation the agent reads.

## Recipes (`recipes/`)

A stimpack may ship **package recipes**: deterministic Python that turns library
assets with declared roles plus parameters into a file tree (an icon set, a
logo kit, a crop set). Recipes power "Package as…" in the library, the
`create_package` flow step, and `stimma.packages` in `run_code`. They are
discovered from `recipes/*.py` in the pack root, the way skills are discovered
from `skills/`; a `{"type": "recipe", "path": "..."}` entry in `resources`
adds a module that lives elsewhere.

```
my-stimpack/
    stimpack.json
    skills/...
    recipes/
        social_kit.py        # one or more @recipe declarations
```

```python
from packages.recipes import recipe, Input, Param, Build, png_bytes, fit_square

@recipe(
    id="social-kit", version=1, display_name="Social kit",
    description="Avatar and banner sizes for the usual networks from one mark",
    inputs=[Input("mark", kind="image", square=True, min_size=512)],
    params=[
        Param("background", type="color", default="#FFFFFF"),
        Param("naming", type="naming", fields=["slug", "network", "size"], default="{slug}-{network}-{size}"),
    ],
)
async def build(b: Build) -> None:
    for network, size in (("x", 400), ("mastodon", 400), ("linkedin", 400)):
        mark = await b.image("mark", size=size)
        b.derive(b.name(ext="png", slug=b.slug, network=network, size=size),
                 png_bytes(fit_square(mark, size, background=b.params.background)), source="mark")
```

Rules:

- **Deterministic.** No model calls, no tools, no network, no clock or
  randomness in the output. The runner builds twice in tests and diffs the
  bytes; a recipe that differs is rejected. Judgment goes in params, which the
  package records so rebuilds replay them.
- **Inputs are validated for you** from the `Input` declarations (`kind`,
  `square`, `min_size`, `alpha`). Shape rules apply to vectors as well as
  rasters; `min_size` and `alpha` are raster-only, since a vector has no pixel
  ceiling and is transparent where it draws nothing.
- **Ask for pixels at the size you are about to write**: `await b.image(role,
  size=N)`. A vector is rendered natively at N — every size is its own render,
  which is the point of vector artwork — while a raster comes back as-is for
  you to resample. How a vector becomes pixels is the framework's problem, so
  a recipe never declares render sizes and never learns which engine drew it.
  `build` may be sync or async; it has to be async to await `b.image`.
- **Free names go through `b.name(...)`** (the `naming` param the user can set);
  platform-fixed names (`Contents.json`, `mipmap-*`) are written with
  `fixed=True` and never renamed.
- Trusted code, same as `lib/`: runs unsandboxed with the backend environment.
- `stimma stimpacks validate` reports recipe modules that fail to import.

### Brand identity recipes and cover components

Editable application layouts can be exported with
`await stimma.rasterize_layout(layout_media_id_or_bundle_path, out="application.png")`.
Local CSS font URLs are bundled alongside image sources by `create_layout`,
including URLs in its optional CSS parameter. This uses the existing browser
renderer at the authored canvas dimensions; keep
the editable layout and its assets alongside the PNG when delivering a template.

The built-in `logo-exports` recipe exports one **prepared** artwork treatment
per run: original SVG or raster bytes, proportionate PNGs, and a vector-source
PDF for SVG input. Its sizes are longest edges, not square canvases. Separate
directions and color treatments can use separate runs in the same package.
Artwork preparation and selection belong to the agent, guided by the Brand
Kits skill; the recipe does not recolor or compose a new logo.

`palette-exports` consumes a JSON member containing named sRGB colors, usage
roles and optional foreground/background pairs. It writes JSON, CSS variables
and a readable text reference, including pair contrast results when requested.
Fetch each recipe's current guidance and schema through `stimma.packages`
before building inputs; `guidance(recipe_id)` includes the declared input roles
and parameters alongside the usage notes. Recipes never author cover HTML.

Agent-authored covers can use `stimma-swatch` (six-digit `value`, `label`,
optional `usage`) and `stimma-type` (bundled font `ref`, `label`, authored sample
text). Both expand to static HTML and survive offline/PDF export. They provide
presentation defaults, not a fixed brand-kit layout. The agent controls
composition with ordinary HTML/CSS; `stimma-grid columns="2"` optionally pairs
arbitrary content groups in desktop/PDF and stacks them on phones. Typography
and requested cover colors remain authored choices. Decision status belongs
in visible cover prose and a useful design-record extra, not in recipe output
or a pretend approval widget.

Inspect `await draft.preview_html(width=390)` and a desktop width before saving.
It returns the complete screen capture and readable `slices`; inspect through
the footer. `await draft.preview_pdf()` separately checks the printed guide and
reports any explicit `stimma-section page` group that spills across PDF pages.
Intentionally flowing content can omit `page`; saved-package exports retain
their existing behavior.

For editable applications, `await stimma.export_layout_html(layout_id, out="application.html")`
uses the app's HTML exporter to embed the layout bundle's fonts and images.
Include that file instead of a raw workspace HTML file with unresolved resources.
The authored print CSS stays with the application; it does not inherit the guide.

## Fluent vocabulary (`vocab/`)

Fluent's lists (hair colors, lighting, rooms, the kinds of slot, the country table) are data in
the first-party `stimma-essentials` pack's `vocab/` folder. `vocab/manifest.json` holds `schema`
(the file format, `SCHEMA` in `prompt_programs/vocab_source.py`), `release` (a whole number,
bumped on every change), `tree_sha` (a hash of every JSON file but the manifest) and the
top-level `namespaces`.

The app bundles a pinned snapshot in `backend/prompt_programs/vocab/`. Each profile chooses its
base whole: the dev stimpacks copy (`stimma stimpacks dev`; live), else its installed essentials
when the schema is one the app reads, the release is not older than the snapshot's, the files
match `tree_sha` and the tree loads strictly, else the snapshot. `GET
/api/prompt-programs/vocabulary` reports the choice under `base`. `STIMMA_VOCAB_ROOTS`
(separated like PATH) adds roots after the base for development and evals.

Change the lists in stimma-essentials, then `stimma vocab release <vocab dir>`, publish the pack
(`stimmacloud stimpacks publish stimma-essentials`), and `stimma vocab sync <vocab dir>` to
refresh the app's snapshot. Never edit the snapshot by hand; a test checks its `tree_sha`.
Other packs' `vocab/` folders are not loaded yet.

## Developing and testing

### Without a source checkout (packaged app)

Everything needed ships in the app, anchored on the **Stimpacks** page:

1. **Open Folder** (header button) reveals the profile's stimpacks folder.
   Every child directory is one pack. Drop a pack in — or edit any file in
   place — and it's picked up **live**: the loader re-reads from disk on every
   agent turn, no restart or reinstall.
2. **Validate** (card menu) runs the same checks as the CLI and shows the
   report in-app.
3. Test in a chat: the skills (book icon) menu on the input bar shows what's
   eligible; ask the agent something the skill should shape.
4. **Download as Zip** (card menu) produces the shareable artifact;
   **Publish to Marketplace** (card menu, your own packs) submits it for
   listing — first publishes are moderated before going live.

### With a source checkout

The dev loop, end to end:

```bash
# 1. Scaffold: create <dir>/my-stimpack/{stimpack.json,skills/<slug>/SKILL.md}

# 2. Validate — parses with the app's real loader; errors exit non-zero
stimma stimpacks validate path/to/my-stimpack

# 3. Live-test: point the app at the PARENT directory (each child dir = one pack)
stimma stimpacks dev path/to/dir-containing-packs
#    SKILL.md edits are picked up live — no publish, no reinstall.
#    Open a chat and check the skills (book icon) menu on the input bar;
#    ask the agent something the skill should shape; for tool-targeted
#    skills open a matching tool and check the same menu there.
stimma stimpacks dev --off   # when done (dev packs shadow installed ones by name)

# 4. Package: zip the pack directory (drag-drop the .zip onto the Stimpacks
#    page to install; `Download as Zip` on any card shows the expected shape)
cd path/to/my-stimpack && zip -r ../my-stimpack.zip . -x "*.DS_Store" -x "*__pycache__*"
```

`validate` reports the pack as the agent will see it — every skill with its
per-environment eligibility and resolved lib modules — and catches the common
mistakes: missing descriptions, `provides` naming a module `lib/` doesn't
have, module collisions, unknown `environments` keys, empty bodies, a root
`SKILL.md` shadowed by `skills/`.

## Distribution

- **Marketplace**: use **Publish to Marketplace** on the pack's card in the
  app (requires a signed-in Stimma Cloud account). First publish creates the
  listing and goes through moderation; later publishes bump the version.
  First-party packs live in the sibling `stimma-skills` repo and publish with
  `stimmacloud stimpacks publish`.
- **Direct sharing**: send the zip; recipients drop it on the Stimpacks page.

## Skill lifecycle at runtime

1. **Discovery**: eligible skills are surfaced to the agent per environment
   (name, description, provided imports) via system reminders
2. **Invocation**: the agent calls `skill(action="invoke", name="<pack>/<slug>")`,
   or the user activates from the skills menu; the body lands in context
3. **Execution**: the agent works with its normal tools, guided by the skill
4. **Authoring**: the profile's stimpacks folder is mounted into every
   chat workspace as `skills/`, so the agent develops skills with its
   ordinary file tools — write `skills/<slug>/SKILL.md` (plus `lib/*.py` and
   `provides:` for bundled Python), then `skill(action="list")` to confirm
   it parsed and `invoke` to test it in the same conversation. Ask it to
   "make a skill for this" or "turn what we just did into a skill".
   Marketplace-installed packs are read-only to the agent's file tools (an
   update would overwrite edits). To change one, fork it: copy the skill's
   folder to `skills/<slug>/` and keep the same `name:` — a local skill
   shadows a marketplace skill of the same slug everywhere (reminders, menus,
   tool surfaces, and invoke by either name), and is labeled as yours.
   A fork stops getting the original's updates, so the agent asks before
   making one and offers a new skill or a memory note instead; Settings →
   Stimpacks lists every fork with a Reset action that sets it aside.
   A pack whose `.marketplace.json` can't be read is still treated as an
   install: read-only, and never shadowing another skill.

## Checklist for new stimpacks

- [ ] `stimpack.json` has name, display_name, description, version, `format: 1`
- [ ] Every skill folder has a `SKILL.md` with complete frontmatter
- [ ] Each description is one specific sentence (~10 words) — it's the invoke signal
- [ ] `environments` reflects where the skill genuinely helps (default: chat only)
- [ ] Bodies teach principles, not rigid procedures
- [ ] Skills with `lib/`: `provides` lists every importable module, and the body documents the API
- [ ] `stimma stimpacks validate <pack>` passes with no errors
- [ ] Tested live via `stimma stimpacks dev`: the agent invokes it when relevant and the output improves


### Editing an existing package

`pkg = await stimma.packages.open(media_id)` opens an exact saved revision.
Inspect `await pkg.manifest()` and `await pkg.preview()`; the preview includes
`_stimma/cover.src.html`, the editable agent-authored guide. Existing members,
run files, recipe versions, paths, extras and tile are preserved. Opening does
not update linked masters or rerun recipes. Add new members and runs normally.

For a targeted replacement, use `await pkg.replace_member(member_id, path)`
and `await pkg.rerun(run_id)` for every dependent run. Saving or previewing
rejects changed sources with stale outputs. Rerun preserves the run id/root;
other runs remain unchanged. Refresh the guide with `set_cover`, save, and
use `stimma.show(..., revises=existing_asset_id, revision_note="What changed")`
to commit the new revision to the original package. Editing a preview folder
alone does not mutate the draft.

Python locals reset between code calls. `await pkg.preview()` returns a resumable
workspace snapshot: pass that folder to `await stimma.packages.open(folder)` in
the next call to continue the inspected draft without saving a library item.
`preview_html()` and `preview_pdf()` also return this folder in `draft`. Opening
the original integer media id starts over from that saved revision. Snapshots
are hash-checked; edit the restored draft through its API, not the snapshot files.

Replace an existing loose extra with `pkg.replace_file(manifest_path, path)`.
It keeps the original name and path. `add_file` adds a separate extra even when
its requested name already exists; it never silently replaces existing work.
