# Agent library queries

The `library` agent tool and `stimma.library` Python SDK share filtering and
lineage implementations. Discover fields with `library(action="browse_schema")`
or `await stimma.library.schema()`. Discover recorded values with `browse_options`
or `await stimma.library.options("loras")` (also models, task_types, direct_tools,
tags, folders, and other facets).

## Find

`library(action="browse", filters=..., limit=20, offset=0)` and
`await stimma.library.query(filters, limit=20, offset=0)` return a page containing
`items`, `total`, `has_more`, `limit`, `offset`, `applied_filters`, and `sort`.
Advance `offset` by the page's item count until `has_more` is false. Limits are
1–500. The older SDK `browse()` and `search()` methods return lists and accept
filters and offsets too. Search is text matching, not semantic/vector search.

Text fields: `prompt_query`, `negative_prompt_query`, `query` (positive prompts), `filenames`,
`models`, `loras`, `task_types`, `direct_tools`.

```python
page = await stimma.library.query({
    "media_types": ["images"],
    "loras": {"include": ["portrait*"], "exclude": ["*draft*"], "match": "glob"},
    "prompt_query": {"include": ["sunset", "ocean"], "mode": "all"},
})
```

- A string or list means `contains` matching, with any included term sufficient.
- Objects accept `include`, `exclude`, `match` (`contains`, `exact`, `glob`), and
  `mode` (`any`, `all`). Excluded terms must all be absent. Fields combine with AND.
- Glob operators are `*` and `?`; brackets, SQL `%`, and SQL `_` are literal.
  Matching uses SQLite case-insensitive LIKE (ASCII case folding).
- Model, LoRA and filename exact/glob matching accepts full paths or basenames;
  path separators are normalized. Prompts search imported/extracted, rendered,
  and original user prompts. Negative prompts are separate.
- Models, LoRAs, task types and direct tools describe the payload's own recorded
  generation. The legacy `tools` facet includes tools inherited from ancestors.
- Other facets include media types, resolution buckets, folders, tags,
  markers, generated status, creation date bounds, and exact `media_ids`.
  Use the schema for their supported values and include/exclude syntax.
- Unknown fields, invalid matching modes, and inappropriate action arguments
  fail with an error instead of silently broadening the query.

The default `scope="assets"` searches current, active library Assets, scoped to
the chat's project when present. `scope="media"` explicitly searches profile-wide
nondeleted, nonephemeral payloads, including intermediate media and old revisions.
Tags and markers require Assets scope. Pending metadata and unavailable files
remain discoverable; result summaries report their status.

## Inspect and traverse

`library(action="inspect", media_ids=[...])` or
`await stimma.library.inspect([...])` returns metadata and history for up to 500
IDs without copying files. Missing/deleted/ephemeral IDs return status placeholders.
Use `get(media_id)` when the actual file is needed in the workspace.

`lineage` accepts one `media_id` or a batch of `media_ids`, `direction`
(`parents`, `children`, `ancestors`, `descendants`), and `relationship`
(`derived`, `inspired`, `all`; default derived).

The response contains `roots`, `edges`, endpoint `items`, `total`, and `has_more`.
Pagination counts **edges per root**, not media. An edge contains
`root_media_id`, `source_media_id`, `output_media_id`, `task_type`,
`relationship_type`, `source_order`, and `input_role` when recorded. Shared
descendants keep every input edge; recursive traversal terminates even with cycles.

Optional `filters` select reached sources when going upstream, or reached outputs
when going downstream. They do not prune traversal through nonmatching media.
They use Media scope: ancestors need not be standalone Assets.

For videos based on Klein 9B images, find matching images in Media scope, then
traverse descendants with a video endpoint filter. Use options to discover the
recorded model names; paginate both searches and traversal for an exhaustive result.

```python
images = await stimma.library.query({
    "models": {"include": ["*klein*9b*"], "match": "glob"},
    "media_types": ["images"],
}, scope="media")
graph = await stimma.library.lineage(
    media_ids=[item["media_id"] for item in images["items"]],
    direction="descendants", filters={"media_types": ["videos"]},
)
```

For upscaled videos and their originals, find video outputs whose own `task_types`
match the recorded upscale task, then traverse `parents`. Pair each edge's
`source_media_id` with `output_media_id`; preserve input roles/order for multi-input
steps. A non-null `asset_id` on endpoint summaries identifies a current library Asset.

Lineage only claims **recorded relational edges**. Imported files and older records
may contain history snapshots without navigable edges; `inspect` exposes these
snapshots and raw metadata. External or deleted sources are reported explicitly.
No edges is not proof that an item has no ancestry. Model names are recorded labels
or parameters, not inferred identities. Missing provenance cannot be reconstructed
by a query.

The lineage action now returns graph pages; callers that previously read
`lineage()["history"]` should use `inspect()["items"][0]["history"]`.

## Organize into projects

`library(action="project", operation=...)` lets the agent put finished work in a
project without the user leaving the chat:

| Operation | Does |
|---|---|
| `list` | Live projects (`project_id`, `name`), plus this chat's project |
| `create` | New project named `project_name` (empty is fine; the UI shows Untitled) |
| `rename` | `target_project_id` gets the new `project_name` |
| `add` | Assets (`asset_ids`/`media_ids`) and/or a collection (`collection_id`/`collection_name`) into the project; a collection brings its Assets |
| `remove` | Assets out of the project |
| `move_chat` | This chat, its workspace and its history into the project |

Every change broadcasts the same websocket events as the HTTP routes
(`project_created`, `project_updated`, `project_assets_changed`,
`collection_updated`, `chat_updated`), so open views update live.

`move_chat` is deferred to the end of the turn. A running turn holds its
workspace path in tool calls, shells and code sandboxes, and the HTTP route
refuses to move a running chat for the same reason. The request is held in
memory (`agent.v2.service.request_chat_move`) and applied when the run ends,
however it ends, including a pause for permission or `ask_user`. The next
turn then starts in the project workspace, with `stimma.project_path` and
the project memory available. It is refused while the chat has background
work running, since that work still writes to the old workspace. A server
restart before the turn ends drops the move.

## What is said

Background work listens to every audio file and every video with sound and stores
the words with a time for each (`speech/`, table `media_speech`, phase `speech`).
`stimma.transcript(target)` in `run_code` returns them for a media id or a workspace
path; `library.get` shows the state and the first words under `speech`, or null with
a `speech_note` when nobody has listened yet. The HTTP API has
`GET /api/media/{id}/speech`, MCP has `content_get` with `action: "transcript"`.

- **Models.** Parakeet TDT 0.6B v3 (through onnx-asr) writes down the words,
  Fairforth Align places them. The recognizer's files are the ones the desktop app
  dictates with, kept once in `<cache>/voice-models/`.
- **On demand.** Media background work hasn't reached is listened to in the app
  process during the call and stored; first result wins (`speech/store.py`), as with
  faces. Workspace files and run intermediates are not stored.
- **Voices made from text** keep that text (`words_from: "text"`); only the times
  come from the sound.
- **States.** `words`, `none`, or `unclear` when the recognizer isn't sure enough
  over a stretch of sound (`speech/listen.py` `CLEAR`): stray noises and languages it
  doesn't know. Japanese, Chinese and Korean mostly come back as `none`; Norwegian
  can pass as wrong Swedish or Danish.
- **`time_sure`** is false where the two models disagree on a word's time.

Measured on hand-labeled recordings, a word's start against the label:

| | Median | Within 42 ms | Bias |
|---|---|---|---|
| Read speech (TIMIT, 2,051 words) | 12 ms | 90% | -5 ms |
| Conversation (Buckeye, 4,205 words) | 14 ms | 83% | -1 ms |
| Read speech, music 10 dB under it | 16 ms | 82% | -2 ms |
| Read speech, music 3 dB under it | 18 ms | 76% | 0 ms |

## Similarity and embeddings

Background indexing stores a CLIP embedding for every library image and an
identity embedding for every detected face. The `stimma` SDK exposes both in
`run_code`; `sdk_help("similarity")` lists the methods for the agent.

| Method | Answers |
|---|---|
| `detect_faces(target)` | Faces in an image (media id or workspace path): `id`, `bbox`, `area`, `confidence`, `embedding`, most confident first |
| `face_similarity(a, b)` | Same person? Cosine plus which faces were compared |
| `find_faces_like(ref, *, limit=50, min_similarity=None)` | Every library shot of this person, best face per image |
| `clip_embedding(target)` | The CLIP vector, `dim` and `model` for a media id, workspace path or text |
| `clip_similarity(a, b)` | Look/content similarity between any mix of media, paths and text |
| `find_similar(ref, *, limit=50, min_similarity=None)` | The library's "find similar", by image or text |
| `pairwise_similarity(targets, *, kind="clip"\|"face")` | N×N matrix (N ≤ 64) for duplicate/diversity checks |

Face similarity is identity; CLIP is visual and semantic similarity (scene,
style, subject, near-duplicates). The two answer different questions.

References. A media id reads the stored embedding. A face reference is an
entry from `detect_faces`/`find_faces_like` or `{"face_id": n}`; a media id
used as a face means its largest face. A workspace path (or `ToolResult`) is
embedded live with the loaded models and never inserted into the library.
For CLIP, a string naming an image file is a path and any other string is
text. Search results are dicts with `media_id`, so they can be passed back in.

Faces on demand. Stored faces are returned as they are. Anything the indexer
hasn't finished (pending, processing, failed) is detected in the app process
during the call and stored, so a face call never waits on the indexer's queue
and an empty result always means the image was looked at. The indexer and the
app both store through `face_index.store_faces`: one transaction, first result
wins, so face ids already handed out stay valid. Run intermediates are detected
but not stored. `find_faces_like` first scans up to 64 of the newest unscanned
images and reports any others as `not_searched`. `library.get` doesn't scan: for
an unscanned image `faces` is null, with a `faces_note` naming `detect_faces`.

CLIP waits. Media whose CLIP vector is still pending is waited on (the indexer is
woken, then the status is polled) for up to 60 seconds. Failed indexing,
non-visual media, and run intermediates raise with a message naming the
workaround (copy the file into the workspace and pass the path). A media id whose CLIP vector came from an older model is
rescheduled for indexing and waited on, and the library-wide search
reschedules stale candidates the same way as the HTTP similar search.

Population. `find_similar` and `find_faces_like` search the same population as
`POST /api/search/similar` (`routes.media.similarity_search_population`):
live current-revision Asset payloads only, never trashed, deletion-pending,
ephemeral run intermediates, unfinished metadata or unavailable files. The
reference image itself is excluded. Default thresholds come from settings:
`clip_similarity_threshold` (0.75) for image references,
`clip_text_similarity_threshold` (0.225) for text, and
`face_detection.similarity_threshold` (0.55) for faces.

Calibration, measured with the shipped models on 57 single-face public
portraits of two people (804 same-person and 792 different-person pairs):

| Pair | Face cosine | CLIP cosine |
|---|---|---|
| Different people | median 0.03, max 0.20 | median 0.73, p5–p95 0.60–0.79 |
| Same person, different photo | median 0.63, p5 0.32; 94% ≥ 0.35, 66% ≥ 0.55 | median 0.88, p5–p95 0.73–0.95 |
| Same photo recropped and resized | median 0.97 | median 0.99, p5 0.95 |

The 0.55 face default favours precision and misses about a third of genuine
same-person pairs across varied photos; about 0.35 still left a wide margin
over every different-person pair seen. The sample is small (two identities),
so the help text presents these as guidance, not rules.
