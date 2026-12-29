# Seams: every edit outside `backend/productions/` and `frontend/src/production/`

Videos built from clips with a small program are an experiment. Everything lives in
`backend/productions/` and `frontend/src/production/`; the lines below are the only edits
elsewhere. To remove the feature, revert these lines and delete the two folders. Takes are
ordinary media and every version is an ordinary mp4, so nothing is stranded.

## Backend

- `backend/mcp_server/video.py` and the video branches of `server.py`, `content.py`, `documents.py` and `workspace.py` expose program help, checks, rendering and inspection behind the profile switch. Clip previews also use the frame sprite route. The wire tests are in `backend/tests/test_mcp_creative.py`.

- `backend/scalable_image_bundle.py` — adds `"production.source"` to `SCALABLE_INTERNAL_FORMATS` — keeps the program sidecar away from providers, portable manifests and imports, and carries it (with its take pins) when an older version is restored.
- `backend/agent/v2/code_runtime.py` (`StimmaSDK.__init__`) — `self.video = StimmaSDK.NAMESPACES["video"](self)` — gives agent code `stimma.video`.
- `backend/agent/v2/code_runtime.py` (end of module) — `import productions.sdk` — the module registers `StimmaVideoAPI` in `StimmaSDK.NAMESPACES` (code linter, SDK bridge).
- `backend/agent/v2/sdk_help.py` (end of module) — wraps `get_sdk_quick_ref`, `get_sdk_method_help`, `get_sdk_overview` with `productions.help.gate_sdk_help` — mentions `stimma.video` only while the switch is on; off, the wrapped functions' output is returned unchanged.
- `backend/agent_runtime/context_block.py` (`body`) — appends `await video_reminder(session, chat, artifact_context)` — tells the agent about `stimma.video` while the switch is on; it is `""` (dropped) when off.
- `backend/agent/v2/service.py` (`_run_agentic_loop_inner`) — the same reminder for the older agent loop, added only when non-empty.
- `backend/routes/chats.py` — imports `productions.chats as video_chats`; `and not await video_chats.keep(session, chat)` in the two scoped-chat guards (`_get_live_chat_or_404`, `create_chat_item`) — a chat opened only to edit a video becomes an ordinary one with its first message; `video_chats.FALLBACK_NAME` in `is_auto_generated_name` lets that message name it. Such unused chats are rows with `scope_kind = "video_edit"`; the scoped-chat sweep ends them.
- `backend/agent/v2/tools/show.py` — `given_title(...)` where an artifact without a title gets one — a video shown without a title has the one it was saved under.
- `backend/main.py` — `include_router(productions.routes.router)` — serves `/api/productions`.
- `backend/pyproject.toml` — adds `productions/tests` to `testpaths` — local runs and CI shards collect the feature's tests.
- `backend/render_fonts/families/` — the font files words in videos are set in (by role: sans, display, serif, condensed, script, mono, rounded). Every doodla render registers `render_fonts` recursively, so prints get them too; `productions/looks.py` lists them. Keep them without the feature: prints use them.

Drawn words (and later shapes and templates) are frames in the app's cache folder (`video-frames/`, see `productions/frames.py`), not in the database; deleting the folder only costs drawing them again.

Not seams, but worth knowing: take pins reuse the print ownership edge (`MediaOwner.root_kind =
"scalable_image_media"`, `role = "take"`, `root_id` = the rendered mp4's media id), so media
deletion releases them and version restore carries them with no further edits. Drafts of hand
edits are `user_preferences` rows keyed `production_draft:<asset_id>`; the switch is the row
`experimental_productions`.
