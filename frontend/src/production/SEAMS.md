# Seams: the video timeline outside this folder

Everything for the video timeline editor lives in `frontend/src/production/`. These
are the only edits outside it. Removing the feature means deleting this folder,
the two test files at the end, and undoing each line below.

- `src/App.vue` — imports `loadProductionsPreference` and calls it beside the Flows preference load — the switch is read once at startup, per profile.
- `src/components/settings/sections/ModelPreferencesSection.vue` — imports `ProductionsSettingRow` and renders it after the Flows row — the "Video timeline" switch in Settings.
- `src/components/chat/ArtifactStage.vue` — imports `ProductionStage` and `useProductionHero` — the split view's editor and its detection.
- `src/components/chat/ArtifactStage.vue` — `'refer-item'` added to `defineEmits` — passes "Refer in chat" up to the chat.
- `src/components/chat/ArtifactStage.vue` — `const { production, productionRef } = useProductionHero(...)` — whether the viewed version is a timeline video while the switch is on.
- `src/components/chat/ArtifactStage.vue` — `<ProductionStage v-else-if="production && active !== false" …>` before the plain hero — shows the editor in place of the plain video.
- `src/components/chat/ArtifactStage.vue` — `&& !production` on the size chip under the hero — the editor has no room to spare for it.
- `src/components/chat/ArtifactStage.vue` — Space calls `productionRef.value.togglePlayback()` when the editor is shown — Space plays and pauses the timeline instead of the hidden video.
- `src/components/SlideshowInfoPanel.vue` — imports `isProductionSidecar` and excludes it from companions — the timeline's source is internal, like a print's.
- `src/components/SlideshowInfoPanel.vue` — the `productionEditor` prop and `save-production`, rendering `SlideshowProductionControls` — the video's controls in the slideshow's side panel.
- `src/components/SlideshowMode.vue` — `useSlideshowProduction`, `SlideshowProductionPicture`, `SlideshowProductionControls`, `shownTransport` and `saveProduction` — the controls (side panel, or the phone's deck), unsaved changes played live, and saving a version.
- `src/utils/mediaProvenance.ts` — `'video_program'` in `NOT_REPLAYABLE_TOOLS` — no "Use these settings": there is no tool page behind it.
- `src/composables/useFlowReferences.ts` — `'shot'` added to `FlowRefKind`, its "Video item" header label both ways, and in the parse pattern — references to items of a video reach the agent and come back as chips.
- `src/views/ChatView.vue` — imports `ProductionRefTray` — the composer's reference chips in a plain chat.
- `src/views/ChatView.vue` — `<ProductionRefTray>` as the fallback of the `context-header` slot — a plain chat shows the chips; a flow's chat keeps its own tray.
- `src/views/ChatView.vue` — `@refer-item="useFlowReferences(chatId).add($event)"` on `ArtifactStage` — puts the referred item into the next message.
- `tests/productionStage.browser.test.mjs`, `tests/fixtures/productionStage.ts` — new files: the editor's browser test and its fixture — kept where the repo's browser tests and fixtures live.
