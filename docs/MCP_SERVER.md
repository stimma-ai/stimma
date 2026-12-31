# MCP server

Stimma exposes an authenticated, profile-bound MCP endpoint (Streamable HTTP) through the existing backend. The server is disabled by default. Enable it and create a connection in the profile’s **Settings → MCP** section. Settings provides the server URL and a one-time connection key per named connection, and shows when each connection was created and last used. Assistant-specific setup instructions live in the [MCP setup guide](https://docs.stimma.ai/mcp/).

## Transports and setup

The native endpoint is `/mcp/profiles/{profile_id}`. It implements Streamable HTTP using the official Python MCP SDK. Each request carries `Authorization: Bearer <connection credential>`.

By default, Settings shows a URL on the computer running the Stimma app: the desktop shell's loopback proxy, which forwards to whichever install the window is on. The proxy carries the device session in `X-Stimma-Device-Session` and passes the assistant's own `Authorization` header through untouched. This route works while Stimma is open and connected.

For agents on another computer, use **Settings → MCP → Direct connections**. Enable **Allow connections from other computers**, then select the server's LAN or VPN address and a stable port (default **9194**). Changes apply at once. The default address is loopback; choose a network address for remote access. Settings shows a profile-specific server URL once it is listening, or the binding error. When connected to a remote Stimma Server, these are that server's addresses and settings. The desktop app can be closed after setup.

The direct listener is disabled by default and belongs to the installation. Only profiles with MCP enabled are accessible. It serves only MCP and its upload/download routes; app settings and other REST APIs remain inaccessible on this port. It uses HTTP: bind it to a trusted network, preferably a VPN such as Tailscale, rather than exposing it to the public internet. Select a specific IP, not a wildcard address. It retains the selected port across restarts and reports collisions instead of silently changing the URL. Interface changes require choosing the new address; an unavailable configured interface is retried automatically.

Existing connection keys work on both routes. New connection setup offers **Through this app** and **Direct to server** when the direct listener is running. The settings API returns `path` (the profile-bound route the app joins to its origin), `endpoint` (the backend's own loopback address), and `direct_endpoint` when listening. Credentials are created through the owner-facing settings API; the server stores their hashes, installation identity and originating profile. MCP requests cannot select another profile through REST headers or query parameters. For setup without a GUI, see [headless MCP setup](HEADLESS.md#direct-mcp-connections).

Assistants connect with the server URL and key directly; there is no local helper to install. Media leaves the server through download links (see Transfers).

## Access and scope

A connection authenticates one configured client on one profile. A profile without a PIN is open as soon as the credential is accepted: there is no unlock step, and `access_open` is a no-op there. A profile with a PIN starts locked; `workspace_get` and tool discovery still work, and `access_open` takes the existing profile PIN. PIN failures are serialized per profile and temporarily delay further attempts. PIN input and rejected validation values are omitted from MCP logs and error responses.

Unlock grants are in memory, keyed by profile and configured client. They survive a client reconnect and disappear when the backend restarts. On a PIN-protected profile they also expire after the profile’s idle timeout; a profile without a PIN is simply granted again on the next call. Chats using the same credential share the grant. Job polling does not extend it. An accepted task can finish after idle expiry, but reading its results or extending it requires an unlocked connection.

Explicit locking, disconnecting, disabling MCP and PIN changes revoke external work. Cancellation cannot undo an operation already accepted by a provider. Desktop input into a delegated chat takes control and invalidates stale MCP continuations. References are signed and bind an entity kind, profile and database identity; a numeric identifier from another profile is never a valid substitute.

Profile context also scopes active chat execution identifiers, pending tool permission identifiers and custom-tool catalogs. These are shared runtime components, so their scoping applies to desktop and MCP execution alike.

## Operation surface

Tool schemas are available through `tools/list`. Families use an `action` discriminant and one flat object per action: the route's body model is inlined, every field that carries an entity reference is named `*_ref` or `*_refs` on input and output alike, and Pydantic titles and internal names are stripped. `operations.py` explicitly selects existing domain functions and derives their typed inputs, then removes private configuration and filesystem fields and replaces entity IDs with signed references. This is a curated adapter, not arbitrary REST dispatch.

The surface groups creative capabilities into a few tool families. External agents create and revise the same library data types as chat through shared builders, revision services, renderers and recipe execution. No internal LLM turn is required for these operations.

| Surface | Purpose |
| --- | --- |
| `workspace_get`, `access_open`, `access_lock` | Bound profile, PIN unlock when the profile has one |
| `tools_search`, `tools_inspect`, `tools_options`, `tools_run` | Find and run generation tools, including batches and chains |
| `jobs_get`, `jobs_cancel`, `jobs_retry`, `interaction_respond` | Progress, cancellation, retries and answering permission or choice questions |
| `agent_start`, `agent_continue` | Delegate creative work to Stimma's agent in a chat the connection created; such chats are tagged and shown as MCP-driven in the app |
| `assets_query`, `assets_get`, `lineage_get`, `media_read`, `media_export` | Search, details with download links, provenance, inline previews, downloads |
| `assets_update` | Trash, restore, change markers and tags, clear expiration or change project membership individually or in bulk |
| `content_get`, `content_update` | Inspect, create and revise editable videos, Prints, Elements, contact sheets, files, images, SVG, Markdown, layouts, sets, grids, sprites and packages. Check timelines, join clips, discover recipes, export files and restore versions |
| `catalog_get` | Markers, tags, sources, skills, supported formats, saved views and Elements |
| `projects_get`, `projects_update`, `collections_get`, `collections_update` | Project context and activity, asset membership, collections and sections |
| `chats_get`, `chats_update` | Read chat metadata, rename, move, trash and restore chats |

Deliberately not offered: Flow control, custom-tool authoring, arbitrary chat contents and forking, saved-view editing, presets, contextual media, entity search, stable selections, facets, permanent deletion, public sharing and shared-selection snapshots. Those are inside-Stimma activities. Existing permitted tools remain discoverable, including installed user tools; `catalog_get` can list saved views.

`tools_run` calls the same SDK dispatch and permission gate used by the agent, without an LLM planning turn. For MCP-driven chats the gate treats a tool's "ask" default as allow: the connection key is the consent, and the assistant would only approve its own question. Explicit denies in tool permissions still block. Media inputs and schema versions are checked before acceptance. Batches retain per-item results. Chains can bind the previous saved media output to a declared media input. The server does not infer an output binding from an arbitrary parameter name.

`agent_start` records the brief, reference roles, selected skills and deliverables in a normal chat. It reuses the existing agent, project context, model resolution and permissions. Permission questions are relayed to the connected assistant, which is trusted to obtain the human’s answer. Responses apply once and cannot change persistent permission policy through MCP arguments.

Choose `tools_run` for a known operation and parameters; choose `agent_start` when Stimma should select tools and creatively iterate. The external assistant can supply business context from other connected systems in its brief.

## Projects and library discovery

Use `projects_get` with `action: "list"` for names and counts, `detail` for context, or
`activity` for running work. Create a project with `projects_update`, then use its
`project_ref` to update `memory`, `additional_instructions` or model choices. Pass the
same ref to `tools_search` to see the tools allowed in that project, and to
`tools_run`, `content_update` or `agent_start` to put work there.

- `assets_query` and `chats_get` accept a `project_ref` or `scope: "unfiled"` for the
  top level. Omitting both searches across projects. Use `chats_update` with
  `action: "update"` and `project_ref` to move an idle chat, or set the ref to
  `null` to move it out of a project.
- `projects_get` and `collections_get` with `action: "for_asset"` and `asset_ref`
  show membership. Inspect a collection's sections and use the returned asset
  refs directly. `assets_update` with `remove_many_from_project` takes
  `project_ref` and `asset_refs` and keeps the assets in the library.
- `catalog_get` accepts `project_ref` for `elements`, `implicit_markers` and
  `saved_views`. Pass a saved view's `filters` object to `assets_query`. Implicit
  markers such as edited and expiring are computed by Stimma and are read-only.
- Use `prompt_query` for generation instructions, `similar_to_text` for appearance,
  and `similar_to` or `similar_face_to` with one to three asset, revision or media
  refs for visual matches. Use `element_refs` for work made with specific Elements.
  Check a shortlist with `media_read`. Tags, markers and collection sections can
  record explicit approval. Similarity and recency cannot establish approval.

There is no separate MCP budget, cumulative spend allocation or renewal protocol. Existing agent/runtime safeguards, tool permissions and cancellation remain in effect.

## Receipts and recovery

`mcp_operations` stores durable task acceptance and mutation receipts. Synchronous database mutations use a transaction that commits the change and its receipt together. Request identity includes the configured client, operation and request key. Reusing a key with changed input returns `request_key_conflict`.

Long-running or filesystem-affecting operations return a durable job before execution. Retrying acceptance retrieves that job rather than launching it again. The job links its ordinary chat, controller version, visible events and retained result manifest. Follow-ups and question responses require the current controller version and their own retry key.

Work whose backend execution disappears is marked interrupted when recovered. Unknown provider outcomes are retained and excluded from automatic retries. A batch retry selects only explicitly failed items; it preserves successful outputs. No operation receipt is a promise that an external provider supports transactional rollback or exactly-once billing.

`tools_run` accepts optional `batch_labels`, one string per item in `batch`. Every attempted item echoes its label on success or failure. Labels are bookkeeping and never provider parameters. A retry runs only confirmed failures, echoes their labels and `original_index`, and links to the original receipt through `retry_of`; successful original outputs stay in the original job. `index` is local to each job's batch.

Delegated results contain `outputs` (exact Asset, revision and Media refs explicitly shown as final), `summary` (the agent's closing message, including reported limitations), and `shortfalls` (reported errors and a missing-output-count notice when applicable). Intermediate displays are excluded. A later final revision of the same asset supersedes its earlier final display within the turn. A follow-up starts a new result for that turn. These receipts report work; they do not verify creative quality or approve deliverables. `succeeded` means execution ended.

Poll `jobs_get` with `after` set to the previous `next_cursor` for incremental events. Stop polling at `succeeded`, `failed`, `cancelled`, `interrupted` or `control_changed`; respond to `input_required` using `interaction_respond`.

Copy `job_ref`, `controller_version` and the current `interaction.interaction_ref`
into `interaction_respond`. For a question, send `response.answer` or a zero-based
`response.choice_indices` list with one index per question in order. For a tool
permission, relay the user's decision as `response.approved`. It applies once.
After a delegated turn completes, `agent_continue` can supply new `references`
with a `ref`, `role` and `note`, including a reusable Element.

## Video

Use `media_read` to preview six frames from a clip and `media_export` for the
original. To concatenate matching clips, call `content_update` with
`format: "join_video"` and ordered `segments`. Each segment takes a `ref` and
optional frame counts `trim_head`, `trim_tail` and `overlap`. The last field
skips duplicate frames at the start of a continuation.

When `workspace_get` reports `productions_enabled`, a video can also keep an
editable program, named takes, titles, sound and timeline controls alongside its
rendered MP4. `content_get` with `action: "video_help"` returns the program API.
Check an edit without rendering by calling `content_get` with an object like this
and replacing the placeholder with a clip's signed ref.

```json
{
  "action": "video_check",
  "program": "@production(width=1280, height=720, fps=24)\ndef build(p):\n    p.shot(\"opening\", \"wide\")",
  "slots": {"wide": [{"ref": "<media_ref>", "label": "Day", "marks": {"door": 0.5}}]}
}
```

Review the timeline and warnings. Replace `action` with `"format": "video"`, add
`request_key` and call `content_update`. Poll `jobs_get` for the rendered asset.
Inspect it with `content_get` and `ref` to retrieve the program, takes, saved
edits, any desktop draft and the effective timeline.

For the next cut, use `source_ref` to check or copy that version. To save a
revision, pass `target_asset_ref` and `expected_current_revision`. They supply the
base automatically. Omitted program and slots carry over. New takes append to
each slot unless wrapped in `{"replace": [...]}`. Use `choose: {"wide": "t2"}`
or a zero-based index. `edits.params` changes controls, `edits.order` sets the main
track order and `edits.overrides` applies changes by item ID. For example,
`{"opening": {"speed": 1.25, "mute": true}}` speeds up and mutes the opening shot.
Trims and marks use seconds. Current drafts carry forward, while inspecting an
older version shows that version's own edits.

## Prints, Elements and contact sheets

- For an editable Print, get `action: "print_help"` from `content_get` for a
  Doodla example. Supply a drawing operation or `fonts` as `topic` for details.
  Save with `format: "print"`, `program`, `props` and optional `palettes`.
  Image controls take `{"ref": "<media_ref>"}` or a list of those objects.
  Inspect the result for the source, control schema, dimensions and pins.
  To re-render, supply a source or a guarded revision and only the changed
  controls. Replaying image editor adjustments requires a connected app window.
- Use `format: "element"` with `title`, `kind`, `description`, `instructions`,
  `tags`, `loras` and `media_menu` as needed. Each menu entry has a stable `key`
  and a `ref`. An asset ref follows later revisions. A media or revision ref
  embeds the exact version. Choose a `cover_member_key` and put companion files
  under `files/`. A revision preserves omitted fields and replaces the menu
  when supplied. Inspect an Element for its outputs, or an output for `made_with`.
- Use `format: "sheet"` with contact-sheet `html` and stable component IDs.
  Put signed refs in kit attributes such as
  `<stimma-media id="hero" ref="<media_ref>"></stimma-media>`.
  Inspect the sheet to read its HTML, answers and comments without consuming
  feedback. Reuse component IDs across versions to keep review anchors attached.

## Creative documents and retries

Generate `request_key` yourself: any unique string of 1–128 characters, such as a UUID.
It is a top-level argument, not a reference issued by Stimma. Reuse a key only to retry
identical input after a lost response. Changed input needs a new key. Missing keys are
reported against the requested action or format, before accepting any work.

`content_update` returns a job; poll `jobs_get` for the resulting references:

- `format: "set"`: `members` is the complete ordered list of asset/media refs.
- `format: "grid"`: add `title`, `row_headers` and `col_headers`; members are row-major
  and their count must equal the product of the header counts. To extend or reorder,
  inspect with `content_get`, then submit the replacement list and headers. When one
  side covers several parameters, its headers name the values, such as
  `{"Steps": 500, "LoRA": "Chard"}`, and the viewer offers toggles for each name.
- `format: "package"`: provide an authored `cover` HTML string, `members` with `ref`
  and optional `id`/`role`, `files`, and `runs`. Recipe inputs map declared roles to
  member IDs. `content_get` with `action: "recipes"` supplies schemas and guidance.
  To edit, `source_ref` opens a saved package; member `replace`, file `replace` and run
  `rerun` preserve existing identities. Unchanged members and runs remain in place.
- `format: "layout"`: `files` entries have `name` and either `text` or `source_ref`
  for binary assets. A bundle needs `index.html`. `source_ref` starts from an existing
  layout; `files` replaces/adds and `remove_files` removes named files.
- `format: "sprite"`: `document` carries the sprite timeline and production metadata.
  References in base_image, portrait and per-animation fields use `{ "ref": "media:…" }`;
  the server resolves content hashes and retains exact media through container membership.
- `format: "export"`: `source_ref` and `output_format` export layouts (HTML/PNG),
  packages (HTML/PDF/PNG preview), SVG (PNG), or sprites (the export-dialog targets).
  For layouts and physical Prints, `print-pdf` supports `bleed` in inches and
  `crop_marks`. For unedited physical Prints choose `dpi` of 300 or 600.
  Results are retained media with a download link, not additional library assets.
  `media_export` downloads original media or a complete bundle ZIP.

To revise a library asset, include `target_asset_ref` and `expected_current_revision`.
A stale guard returns `revision_conflict`. `content_get` with `action: "transcript"` returns what is said in an audio or
video asset, with a start and end in seconds for each word. `content_get` with `action: "revisions"`
lists saved states; `content_update` with `format: "restore"`, `revision_ref` and the
same guard creates a new current revision without deleting history.

For generation, inspect `task_types` and the parameter schema. Use `task_type`
to pick a mode. Pass signed references in image, mask, video, audio and file
pickers and nested `x-media` fields such as keyframes. Stimma resolves the exact
input versions when it accepts the job. A `chain` step can name the media
parameter it takes from the preceding step in `input_from_previous`. To save
the final result of a single run or chain as a new version, supply the same
revision guard as for content edits. If another edit lands while the tool runs,
Stimma saves the result as a separate asset and returns a warning.

`tools_run` accepts either `parameters` or `batch`. Every batch entry is a complete
parameter object, not a patch over `parameters`. Batches run sequentially, up to 200
items; `title` names the chat and `batch_labels` labels each receipt. `jobs_get` returns
completed item outputs while running, plus total/completed/failed/interrupted/remaining
counts and the active index. Confirmed provider failures can be retried with `jobs_retry`;
unknown outcomes need inspection. Restarting preserves completed receipts and never
replays generation automatically.

`tools_inspect` returns a schema version computed from the full current descriptor.
Large enums are compact by default; use `tools_options` to search their values, or
`include_options: true` for the complete schema. `fields` narrows returned properties;
`refresh: true` asks the existing provider to rediscover tools and model options before
returning its descriptor. A schema version describes advertised options; it cannot
promise that a model file will remain available while an external process changes it.

## Transfers

`workspace_get` returns an `upload_url`, a signed link bound to the connection. POST the file body with an `X-Filename` header. A normal upload creates an asset immediately. Optionally set `X-Stimma-Project-Ref` to the destination project ref. For external edits or composites, add `X-Stimma-Stage: true` to retain the upload provisionally and receive a `media_ref`. Set `project_ref` when saving a staged upload.

Staged uploads also accept loose supporting files such as fonts, JSON, PDFs and archives for package members or layout files. These bytes are retained without creating an unsupported standalone library Asset.

Save that upload using `content_update` with `format: "file"` and `source_ref` for its bytes. `source_refs` independently identifies the library inputs used to make it, in source order; omitting this field uses `source_ref` as the provenance source. Supply a `note` describing the edit. Add `target_asset_ref` and `expected_current_revision` to publish a revision, or omit them to create an asset. Successful saves release provisional upload ownership. Conflicting revisions leave the upload available for recovery. Files retain their stored bytes, format and media metadata; SVG uploads retain the app's standard sanitization. `format: "image"` applies explicit transforms and records the exact transform list in provenance; an empty list also preserves bytes.

Uploads enter the existing upload and Asset services and never select a server destination directory. Downloads are plain `GET` links: asset details and media objects carry `download_url`, and `media_export` returns one on demand from any result's `media_ref`. The link is bound to the connection and its current unlock grant, expires after four hours (also shown as a UTC `expires` query parameter) and stops working after relocking. No key or headers are needed. Download files into the external project before integrating them: these links are temporary transfers, not permanent hosting URLs. Links use the origin of the connection: the desktop relay or the direct MCP listener. Directory media is delivered as a complete ZIP bundle, with symlinks rejected. Downloads support byte ranges and include a SHA-256 checksum header.

Inline images and video frame strips are bounded to 1024 pixels on the longest edge. Small SVG, Markdown, text and JSON documents can be returned as text. Sets and grids return their structured members. Other formats use original-file delivery.

## Validation

Run from the repository root:

```sh
tools/stimma lint backend
tools/stimma test backend
tools/stimma test acceptance
```

The backend MCP tests cover the protocol, transfers, profile and credential boundaries, receipts, retries and desktop takeover. `test_mcp_creative.py` exercises project workflows, video rendering, editable documents and agent interactions over HTTP. `test_mcp_generation.py` exercises the queue with the app's test provider, including chained video and concurrent revisions.
