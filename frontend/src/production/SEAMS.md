# Seams: the video timeline outside this folder

Everything for the video timeline editor lives in `frontend/src/production/`. These
are the only edits outside it. Removing the feature means deleting this folder,
the two test files at the end, and undoing each line below.

- `src/App.vue` — imports `loadProductionsPreference` and calls it beside the Flows preference load — the switch is read once at startup, per profile.
- `src/components/settings/sections/ModelPreferencesSection.vue` — imports `ProductionsSettingRow` and renders it after the Flows row — the "Video timeline" switch in Settings.
- `src/components/chat/ArtifactStage.vue` — imports `ProductionStage` and `useProductionHero` — the split view's editor and its detection.
- `src/components/chat/ArtifactStage.vue` — `VideoTitle` in the header, while `isVideoNamed` — a video is renamed where its name shows.
- `src/components/chat/ArtifactStage.vue`, `src/views/ChatView.vue` — the `agentWorking` prop, passed on to `ProductionStage` — on a phone the video says that the agent is at work.
- `src/components/chat/ArtifactStage.vue` — `'refer-item'` added to `defineEmits` — passes "Refer in chat" up to the chat.
- `src/components/chat/ArtifactStage.vue` — `const { production, productionRef, productionActions, canEditVideo, startEditingVideo } = useProductionHero(...)` — whether the viewed version shows as a timeline while the switch is on, and whether a plain clip can become one.
- `src/components/chat/ArtifactStage.vue` — in the header, `<div v-if="production" ref="productionActions">` and the Edit button after it — where the editor's Edit, Done, Save version and Discard go, and Edit on a plain clip.
- `src/components/chat/ArtifactStage.vue` — `<ProductionStage v-else-if="production && active !== false" …>` before the plain hero — shows the editor in place of the plain video.
- `src/components/chat/ArtifactStage.vue` — `&& !production` on the size chip under the hero — the editor has no room to spare for it.
- `src/components/chat/ArtifactStage.vue` — Space calls `productionRef.value.togglePlayback()` when the editor is shown — Space plays and pauses the timeline instead of the hidden video.
- `src/components/SlideshowInfoPanel.vue` — imports `isProductionSidecar` and excludes it from companions — the timeline's source is internal, like a print's.
- `src/components/SlideshowInfoPanel.vue` — the `productionEditor` prop and `save-production`, rendering `SlideshowProductionControls` — the video's controls in the slideshow's side panel.
- `src/components/SlideshowMode.vue` — `useSlideshowProduction`, `SlideshowProductionPicture`, `SlideshowProductionControls`, `shownTransport` and `saveProduction` — the controls (side panel, or the phone's deck), unsaved changes played live, and saving a version.
- `src/components/SlideshowInfoPanel.vue` — `canEditVideos` in the condition of the Edit action — Edit shows for videos too.
- `src/components/SlideshowMode.vue` — `videoEditHost`, the video branch in `handleEditImage`, and the Edit row in the phone's More sheet — Edit on a video opens the video editor.
- `src/components/media/MediaContextMenu.vue` — `videoEditHost`, the video branch in `handleEditImage`, `canMakeVideo`, `handleMakeVideo`, `handleCopyVideo` and their menu rows — Edit and "Make a copy" on a video, and "Make a video" from several clips.
- `src/components/chat/MediaSelectionBar.vue`, `src/components/sheets/ContactSheetViewer.vue` — `videoPicks`, `makeVideo` and their button — "Make a video" from clips picked in a chat or on a contact sheet.
- `src/components/generation/MediaPickerPopover.vue` — the `multiple` and `usedIds` props, `picked`, `hovered`, `playing`, `addPicked`, `onDouble` and the `pick-many` event — several clips at once, numbered, with their lengths and a preview.
- `src/components/sheets/ContactSheetViewer.vue`, `src/components/sheets/useContactSheet.ts` — `likedVideo`, "Make a video" and "Select N liked" in the review bar, `liked` and `select` — a video from the clips that were liked. Selecting the liked ones is worth keeping without the feature.
- `src/components/generation/MediaPickerPopover.vue` — the `nearby` prop, `showNearby`, `tabUntouched` and their tab — "This chat" as a first tab when adding clips.
- `src/utils/stateRegistry.ts` — declares `video_editor_panel` — whether the properties panel stays open.
- `src/views/ChatView.vue` — `provideVideoEditHost(...)` — a video edited from this chat opens in its own side panel, and its clips are offered when adding.
- `src/views/ChatView.vue` — `openVideoContext()` in `buildArtifactContext` — a message carries the video open beside the chat, and which part is selected in the editor.
- `src/views/ChatView.vue` — the approval card fills the column while the side panel is open (`artifactStage.stageOpen.value` beside `docked || isCompact`) — not part of the feature; keep it.
- `src/utils/mediaProvenance.ts` — `'video_program'` in `NOT_REPLAYABLE_TOOLS` — no "Use these settings": there is no tool page behind it.
- `src/composables/useFlowReferences.ts` — `'shot'` added to `FlowRefKind`, its "Video item" header label both ways, and in the parse pattern — references to items of a video reach the agent and come back as chips.
- `src/views/ChatView.vue` — imports `ProductionRefTray` — the composer's reference chips in a plain chat.
- `src/views/ChatView.vue` — `<ProductionRefTray>` as the fallback of the `context-header` slot — a plain chat shows the chips; a flow's chat keeps its own tray.
- `src/views/ChatView.vue` — `openInDock` and `videoEditorOnScreen` — a docked chat that finishes or asks shows a notice, not its window, while a video is being edited.
- `src/components/ToastContainer.vue` — `videoEditorOnScreen` in `lifted` — notices sit above the editor's undo and zoom bar.
- `src/composables/useArtifactStage.ts`, `src/views/ChatView.vue` — the `hold` option — what the agent shows does not take the place of a video being edited; a notice offers it.
- `src/views/ChatView.vue` — `transcriptLoaded` around `applyStageIntent()` — a chat opened to edit a video shows that one, not its newest. Not part of the feature; keep it.
- `src/views/ChatView.vue` — `referVideoItem` and `@refer-item="referVideoItem"` on `ArtifactStage` — puts the referred item, and a ready request about it, into the next message.
- `tests/productionStage.browser.test.mjs`, `tests/fixtures/productionStage.ts` — new files: the editor's browser test and its fixture — kept where the repo's browser tests and fixtures live.
- `tests/productionWords.browser.test.mjs` — new file: the words of a voice on the strip. They come from `GET /api/media/{id}/speech`, which is not part of the feature.
- `tests/productionGraphics.browser.test.mjs` — new file: drawn words in the editor, with frames the real backend draws.
- `tests/productionCaptions.browser.test.mjs` — new file: captions put in by hand, laid out, drawn and exported by the real backend, and what the panel shows of the things only the agent makes.
