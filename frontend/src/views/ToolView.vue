<template>
  <div class="w-full h-full flex bg-surface-overlay text-content-secondary relative">
    <!-- Slideshow Mode (overlays everything when active) -->
    <SlideshowMode
      v-if="slideshowState.active"
      :total-count="slideshowTotalCount"
      :start-index="slideshowState.startIndex"
      :page-provider="slideshowState.pageProvider"
      :live-item-ids="slideshowState.autoAdvanceOnNew ? slideshowLiveItemIds : null"
      :randomized="slideshowState.randomized"
      :random-seed="slideshowState.randomSeed"
      :auto-advance-on-new="slideshowState.autoAdvanceOnNew"
      :inline="true"
      :context-key="slideshowContextKey"
      @close="exitSlideshow"
      @compare-with-source="handleCompareFromSlideshow"
      @update:current-media-id="onSlideshowItem"
    >
      <!-- The result row, in the bar: auto-trash beside the markers; the
           generation time, Fluent and Remix at the end. -->
      <template #context="{ part, item, vertical, matte, compact, roomy, showInfo }">
        <template v-if="part === 'start'">
          <SlideshowBarButton
            v-if="slideshowResult(item)?.expires"
            :title="`Auto-trash in ${slideshowResult(item).expires} · click to keep`"
            :tone="slideshowResult(item).soon ? 'text-red-400' : 'text-amber-400'"
            :compact="compact"
            :matte="matte"
            data-keep-button
            @click="keepSlideshowResult(slideshowResult(item).job)"
          >
            <ClockIcon class="w-icon-canvas h-icon-canvas" aria-hidden="true" />
            <span v-if="slideshowResult(item).soon && !vertical" class="font-mono text-[11px] tabular-nums leading-none">{{ slideshowResult(item).expires }}</span>
          </SlideshowBarButton>
        </template>
        <template v-else-if="part === 'end' && slideshowResult(item)">
          <!-- A narrow phone has Info in its top row instead. -->
          <SlideshowBarButton
            v-if="!compact || (roomy && slideshowResult(item).time)"
            :title="slideshowResult(item).time ? `Generated in ${slideshowResult(item).time}s · click for details` : 'Generation details'"
            :compact="compact"
            :matte="matte"
            @click="showInfo()"
          >
            <template v-if="slideshowResult(item).time && !vertical">
              <span class="font-mono text-[12px] tabular-nums">{{ slideshowResult(item).time }}s</span>
              <Caret class="-ml-0.5 opacity-70" />
            </template>
            <InformationCircleIcon v-else class="w-icon-canvas h-icon-canvas" aria-hidden="true" />
          </SlideshowBarButton>
          <SlideshowBarButton
            v-if="slideshowResult(item).run"
            title="Use in your prompt"
            aria-haspopup="menu"
            :compact="compact"
            :matte="matte"
            data-use-button
            @click="openUse(slideshowResult(item).run, $event.currentTarget)"
          >
            <FluentIcon class="w-icon-canvas h-icon-canvas" />
          </SlideshowBarButton>
          <SlideshowBarButton
            title="Remix: load this image's settings"
            :compact="compact"
            :matte="matte"
            @click="remixFromSlideshow(slideshowResult(item).job.result_media_id)"
          >
            <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-icon-canvas h-icon-canvas">
              <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 12c0-1.232-.046-2.453-.138-3.662a4.006 4.006 0 0 0-3.7-3.7 48.678 48.678 0 0 0-7.324 0 4.006 4.006 0 0 0-3.7 3.7c-.017.22-.032.441-.046.662M19.5 12l3-3m-3 3-3-3m-12 3c0 1.232.046 2.453.138 3.662a4.006 4.006 0 0 0 3.7 3.7 48.656 48.656 0 0 0 7.324 0 4.006 4.006 0 0 0 3.7-3.7c.017-.22.032-.441.046-.662M4.5 12l3 3m-3-3-3 3" />
            </svg>
          </SlideshowBarButton>
        </template>
      </template>
    </SlideshowMode>

    <!-- Compare Mode (overlays slideshow when active) -->
    <CompareMode
      v-if="compareState.active"
      :left-item="compareState.leftItem"
      :right-item="compareState.rightItem"
      :loading="compareState.loading"
      :error="compareState.error"
      @close="exitCompare"
      @swap="swapCompareImages"
    />

    <!-- Loading State -->
    <div v-if="isInitialLoading && !slideshowState.active" class="flex-1 flex items-center justify-center">
      <div class="flex flex-col items-center gap-4">
        <Spinner size="lg" />
        <span class="text-content-muted text-sm">Loading...</span>
      </div>
    </div>

    <!-- Error State -->
    <ConnectionError
      v-else-if="error"
      :status-code="error.statusCode"
      @retry="loadTool(true)"
    />

    <!-- Tool View (use v-show to keep mounted during slideshow) -->
    <template v-else-if="tool">
      <!-- Unavailable Overlay (semi-transparent, shows cached UI behind it) -->
      <div
        v-if="toolAvailability !== 'available'"
        class="absolute inset-0 bg-overlay-backdrop backdrop-blur-sm z-modal flex items-center justify-center pointer-events-auto"
      >
        <div class="bg-surface border border-edge-subtle rounded-lg p-6 max-w-md text-center shadow-xl">
          <svg class="w-12 h-12 text-yellow-400 mx-auto mb-4" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126zM12 15.75h.007v.008H12v-.008z" />
          </svg>
          <h3 class="text-lg font-semibold text-content mb-2">{{ unavailableTitle }}</h3>
          <p class="text-content-tertiary">
            {{ unavailableSubtitle }}
          </p>
        </div>
      </div>
      <!-- Loading Generation Config Overlay -->
      <div
        v-if="loadingGenerationConfig"
        class="absolute inset-0 bg-overlay-backdrop backdrop-blur-sm z-modal flex items-center justify-center pointer-events-auto"
      >
        <div class="bg-surface border border-edge-subtle rounded-lg p-6 max-w-md text-center shadow-xl">
          <Spinner size="lg" hue="border-t-purple-500" class="mx-auto mb-4" />
          <h3 class="text-lg font-semibold text-content mb-2">Converting generation settings</h3>
          <p class="text-content-tertiary text-sm">
            Converting generation parameters from the source image to match this tool's parameters. This may take a moment.
          </p>
        </div>
      </div>
      <!-- Full-width app header on top, columns below. The header content is
           teleported up from the controls scope into #tool-header-slot so it
           sits above both columns regardless of the Studio/Stage layout. -->
      <div v-show="!slideshowState.active" class="flex-1 min-w-0 flex flex-col min-h-0">
        <!-- Plain page header (PageHeader grammar): no card — the content cards
             below float on base; one hairline separates header from workspace.
             Phones carry the title and Run in the app's compact top bar, and
             everything teleported here is compact:hidden, so the slot goes too
             (it was an empty band with a stray hairline). -->
        <div id="tool-header-slot" :class="pageHeaderClass('compact')" data-page-header="compact" class="compact:hidden"></div>
        <!-- Transient run context (remix banners) lands here as its own card
             so the header card stays fixed-height. Hidden when the teleport
             delivers nothing. -->
        <!-- Top gap lives INSIDE the teleported card's animated wrapper so it
             eases open/closed with the card instead of snapping. -->
        <div id="tool-context-slot" data-keyboard-hides class="flex-none mx-3 empty:hidden"></div>
        <!-- Roomy (an unfolded foldable, a tablet in the phone shell): no drawer.
             Controls on the left; on the right the hero, with the phone's
             sideways strip of results (taller here) pegged to the bottom; the
             agent docked full width beneath, as on desktop. Control panels share the
             remix card’s 12px spacing; media keeps its own matte insets. -->
        <div
          ref="columnsRowEl"
          class="flex-1 min-w-0 flex min-h-0 compact:flex-col roomy:grid roomy:grid-cols-[minmax(320px,40%)_minmax(0,1fr)]"
          :class="roomyStacked ? 'roomy:grid-rows-[auto_auto_minmax(0,1fr)]' : 'roomy:grid-rows-[minmax(0,1fr)_auto_0px]'"
        >

      <!-- Generation Controls. In Studio mode the primary column (left, wide); in
           Stage mode a narrow LEFT sidebar (on the left specifically, to read
           differently from the slideshow). Always order-1 (leftmost). Width is
           always explicit (66.667% in Studio = old flex-1 against w-1/3 sibling)
           so the toggle tweens. No column border adds to the 12px panel gap.
           The transition is suppressed during seam drag so the resize stays 1:1. -->
      <div
        class="flex flex-col min-h-0 min-w-0 order-1 flex-none transition-[width] duration-300 ease-out compact:hidden roomy:flex roomy:col-start-1 roomy:row-start-1 roomy:row-span-3"
        :class="[
          stageResizing ? '!transition-none' : ''
        ]"
        :style="isCompact ? {} : { width: layoutMode === 'stage' ? stageControlsWidth + 'px' : studioControlsPct + '%' }"
      >
       <!-- Controls are floating panels on the matte; content sits on the matte.
            The card holds the scrolling controls and, under them, the agent. -->
       <div class="flex-1 min-h-0 flex flex-col m-3 rounded-lg border border-edge-subtle bg-surface overflow-hidden roomy:mr-0">
       <div class="flex-1 min-h-0 overflow-y-auto scrollbar-stable p-3 pb-6 roomy:overscroll-contain">
        <!-- Header (teleported full-width to #tool-header-slot) -->
        <Teleport defer to="#tool-header-slot">
          <!-- Title, then the tool's facts as meta. One 52px row. -->
          <div class="flex min-w-0 flex-1 items-center gap-3 compact:hidden">
            <div class="w-7 h-7 rounded-md bg-accent/12 flex items-center justify-center flex-shrink-0 text-accent-hi p-1.5"><ToolIcon :tool="tool" bare :ring="false" /></div>
            <HopToToolMenu
              class="min-w-0"
              :source-tool-id="tool.full_tool_id"
              :tool-name="tool.name"
              :source-task-types="tool.task_types || []"
              :custom-name="instanceCustomName"
              :current-tab-id="ownTab?.id ?? null"
              @hop="handleHopToTool"
              @hop-instance="(tab, hopTool) => handleHopToTool(hopTool, tab)"
              @rename="renameInstance"
            />
            <!-- Provider, task types, attribution, output project. Renamed
                 instances condense the tool name onto this row (mirrors the
                 sidebar row contract). -->
            <div class="flex min-w-0 items-center gap-1.5 truncate text-xs text-content-tertiary" :title="headerMetaTitle">
            <template v-if="instanceCustomName">
              <span>{{ tool.name }}</span>
              <span>·</span>
            </template>
            <span v-if="isStimmaCloudTool" class="stimma-cloud-text font-medium">{{ STIMMA_TOOL_PROVIDER_DISPLAY_NAME }}</span>
            <span v-else class="text-content-muted">{{ providerDisplayName }}</span>
            <template v-if="primaryTaskLabel">
              <span>·</span>
              <span>{{ primaryTaskLabel }}</span>
            </template>
            <template v-if="toolAttribution">
              <span>·</span>
              <button
                type="button"
                class="text-content-muted underline decoration-edge-subtle underline-offset-2 transition-colors hover:text-content-secondary"
                :title="toolAttribution.url"
                @click="openAttributionUrl"
              >{{ toolAttribution.label }}</button>
            </template>
            <!-- The output destination is a fact, not a control: it shows at
                 rest only when a project is set, and always in the tooltip. -->
            <span v-if="projectScopeId != null" class="contents">
              <span>·</span>
              <span class="inline-flex items-center gap-1.5 rounded-full bg-overlay-subtle px-2 py-0.5 text-[11px] font-medium text-content-secondary">
                <ArchiveBoxIcon class="h-3.5 w-3.5 flex-shrink-0" />
                <span class="truncate max-w-[180px]">{{ projectScopeName }}</span>
              </span>
            </span>
            </div>
          </div>
          <!-- Compact: hidden; Run is the header control (ToolRunControl) and
               batch/forever live in its sheet. -->
          <div class="flex items-center gap-2 compact:hidden">
            <!-- Edit (frozen-flow tools only): the tool's own page is the obvious
                 place to find "edit this tool". Matches the Presets trigger. -->
            <Button v-if="flowsEnabled && isUserTool" variant="secondary" size="sm" title="Edit this tool" @click="openEditUserTool">
              <template #icon><PencilIcon class="h-icon-nav w-icon-nav" /></template>
              Edit
            </Button>
            <span
              v-if="tool.metadata?.display_price && !hidePricesRef"
              class="px-2.5 py-1 text-xs rounded-full"
              :class="isStimmaCloudTool
                ? 'stimma-cloud-border-solid stimma-cloud-text font-medium bg-overlay-subtle'
                : 'text-content-tertiary bg-overlay-subtle border border-edge-subtle'"
            >{{ tool.metadata.display_price }}</span>
            <!-- Quiet icon group: debug (dev), presets, layout. -->
            <div class="flex items-center gap-0.5" role="group" aria-label="Tool options">
              <IconButton
                v-if="devModeRef"
                size="lg"
                data-tool-llm-debug-trigger
                :active="llmDebugOpen"
                title="LLM Debug (dev)"
                aria-label="Open LLM Debug panel"
                @click="openToolLlmDebug()"
              >
                <BugAntIcon class="h-icon-nav w-icon-nav text-amber-500" />
              </IconButton>
              <PresetPicker
                v-if="tool.full_tool_id"
                :tool-id="tool.full_tool_id"
                :current-state="getCurrentState()"
                :selected-preset-id="selectedPresetId"
                :active-preset-name="activePreset?.name"
                :is-modified="isModified"
                :has-active-preset="hasActivePreset"
                @select="onPresetSelect"
                @saved="handlePresetSaved"
                @save="saveToActivePreset"
                @revert="handleRevertToBaseState"
                @clear="handleResetToDefaults"
              />
              <IconButton
                size="lg"
                class="compact:hidden"
                :active="layoutMode === 'stage'"
                :title="layoutMode === 'stage' ? 'Stage — image primary, steer by chat' : 'Controls primary'"
                @click="layoutMode = layoutMode === 'stage' ? 'studio' : 'stage'"
              >
                <PhotoIcon class="h-icon-nav w-icon-nav" />
              </IconButton>
            </div>
            <BatchRunButton
              :batch-size="versioningNow ? 1 : uiState.batchSize"
              :disabled="!canSubmit"
              :is-mac="isMac"
              :media-batch-count="globalPrefs.batchMode ? mediaInputItems.length : 0"
              @run="submitJob"
              @update:batch-size="uiState.batchSize = $event"
              :single="versioningNow"
            />
            <!-- Forever mode keeps its own solid magenta while it runs; it is
                 the feature's signature, so it is never dressed down. -->
            <ForeverModeButton
              v-if="!versioningNow"
              :is-active="uiState.generateForeverMode"
              :concurrency="foreverConcurrencySetting"
              :idle-limit="foreverIdleLimit"
              :idle-count="foreverModeIdleCount"
              :is-stimma-cloud="isStimmaCloudTool"
              @toggle="stopForeverMode"
              @start="startForeverMode"
              @update:concurrency="setForeverConcurrency($event)"
              @update:idle-limit="setForeverIdleLimit($event)"
            />
            <div v-if="jobsManager && isFromScratch" class="relative flex items-center">
              <OverflowButton size="lg" label="Queue options" :active="stageMenuOpen" @click="stageMenuOpen = !stageMenuOpen" />
              <div v-if="stageMenuOpen" class="fixed inset-0 z-menu" @click="stageMenuOpen = false"></div>
              <div v-if="stageMenuOpen" ref="stageMenuEl" class="absolute right-0 top-full mt-2 z-menu bg-surface border border-edge-subtle rounded-md shadow-lg min-w-[160px] overflow-hidden py-1" @click.stop>
                <template v-if="isFromScratch">
                  <button
                    @click="setImageMode('fit'); stageMenuOpen = false"
                    :class="['w-full px-3 py-2 text-left text-sm flex items-center gap-2 hover:bg-overlay-subtle transition-colors', uiState.imageMode === 'fit' ? 'text-accent-hi' : 'text-content-secondary']"
                  ><span class="w-4">{{ uiState.imageMode === 'fit' ? '✓' : '' }}</span>Fit</button>
                  <button
                    @click="setImageMode('cover'); stageMenuOpen = false"
                    :class="['w-full px-3 py-2 text-left text-sm flex items-center gap-2 hover:bg-overlay-subtle transition-colors', uiState.imageMode === 'cover' ? 'text-accent-hi' : 'text-content-secondary']"
                  ><span class="w-4">{{ uiState.imageMode === 'cover' ? '✓' : '' }}</span>Cover</button>
                </template>
              </div>
            </div>
          </div>

        </Teleport>

        <!-- Transient run context (teleported to #tool-context-slot below the
             header): remix banners in their own card. -->
        <Teleport defer to="#tool-context-slot">
        <!-- flow-expand (grid 0fr→1fr) so the card's height eases open/closed
             instead of reflowing the whole column in one frame. The extra
             wrapper is the overflow-hidden child the pattern requires; the
             card carries its own mt-3 so the gap animates with it. -->
        <Transition name="flow-expand">
        <div v-if="remixSource || dismissedRemix">
        <div>
        <div class="mt-3 rounded-lg border border-edge-subtle bg-surface px-3 pt-3">
        <!-- Inspiration Banner (active remix) -->
        <RemixBanner
          v-if="remixSource"
          :thumbnail-url="getThumbnailUrl(remixSource.mediaId, 256)"
          :prompt-snippet="remixSource.promptSnippet"
          :media-id="remixSource.mediaId"
          :current-prompt="globalPrefs.prompt"
          :rendered-prompt="remixSource.renderedPrompt"
          :show-use-image="!!mediaInputConfig"
          :seed="remixSource.seed"
          @dismiss="remixSource = null"
          @view-source="openRemixSourceInSlideshow"
          @copy-prompt="handleRemixUsePrompt"
          @copy-exact-prompt="handleRemixUseExactPrompt"
          @use-image="handleRemixUseImage"
          @use-seed="handleRemixUseSeed"
        />
        <!-- Inspiration Banner (dismissed interstitial — auto-cleared remix) -->
        <RemixBanner
          v-else-if="dismissedRemix"
          :dismissed="true"
          :thumbnail-url="getThumbnailUrl(dismissedRemix.mediaId, 256)"
          :prompt-snippet="dismissedRemix.promptSnippet"
          :media-id="dismissedRemix.mediaId"
          @restore="handleRemixRestore"
          @dismiss="dismissedRemix = null"
          @expired="handleRemixDismissedExpired"
        />

        </div>
        </div>
        </div>
        </Transition>

        </Teleport>

        <!-- Compact: the card's controls render inside ToolDrawer's body. -->
        <Teleport to="#tool-drawer-panels" :disabled="!drawerMode" defer>
        <!-- Prompt (for task types that need it). -->
        <Teleport to="#tool-drawer-prompt" :disabled="!drawerMode" defer>
        <div v-if="hasPrompt" class="mb-6 compact:mb-0 roomy:mb-3">
          <AIPromptEditor
            ref="aiPromptEditorRef"
            v-model="globalPrefs.prompt"
            @focusout="handlePromptFocusOut"
            @save="preparePromptNow"
            @open-slot="openPromptSlot"
            @left-slot="promptProgram.leftSlot()"
            @open-list="promptProgram.status.value !== 'off' && promptProgram.openEditorList($event)"
            :rows="drawerMode ? 2 : roomyTool ? 6 : (isFromScratch ? 19 : 10)"
            :promptOptions="globalPrefs.promptOptions"
            @update:promptOptions="globalPrefs.promptOptions = $event"
            :placeholder="promptPlaceholder"
            :programs="promptProgram.status.value !== 'off'"
            :suggest-context="promptSuggestContext"
            :suggest-suspended="promptProgram.sessionSuspended.value"
            :suggest-session="promptProgram.sessionGeneration.value"
            prompt-control
            :model-brackets="outputsAudio"
            :slot-marks="promptProgram.marks.value"
          >
            <template #mode="{ openHelp }"><FluentControl
              :program="promptProgram"
              :raw="rawMode"
              :direct="directMode"
              :enhance="enhanceLevel"
              :ideogram-json="enhanceMode === 'ideogram-json'"
              :llm-unconfigured="llmUnconfigured"
              :model-name="tool?.name"
              :has-loras="hasLoras"
              :lora-triggers="globalPrefs.promptOptions?.loraTriggers !== false"
              :lora-notes="globalPrefs.promptOptions?.loraNotes !== false"
              :translate="globalPrefs.promptOptions?.translate"
              :variety="globalPrefs.promptOptions?.variety"
              :last-prompt="lastFluentPrompt"
              :last-run="lastFluentRun"
              @translate="(code) => globalPrefs.promptOptions = { ...globalPrefs.promptOptions, translate: { enabled: !!code, language: code ?? globalPrefs.promptOptions?.translate?.language ?? 'zh-Hans' } }"
              @variety="(v) => globalPrefs.promptOptions = { ...globalPrefs.promptOptions, variety: v }"
              @lora="(key, on) => globalPrefs.promptOptions = { ...globalPrefs.promptOptions, [key]: on ? undefined : false }"
              @way="(w) => globalPrefs.promptOptions = { ...globalPrefs.promptOptions, ...wayOptions(w) }"
              @mode="setDetailLevel"
              @help="(anchor) => openHelp(anchor)"
            /></template>
            <!-- Typing slid the header (and its Run) off the screen: Run comes along. -->
            <template v-if="roomyTool && keyboardSlid" #action>
              <button
                type="button"
                class="ml-1.5 h-9 px-4 rounded-md border-none bg-accent text-accent-on text-[15px] font-semibold disabled:opacity-40"
                :disabled="!canSubmit"
                @mousedown.prevent
                @click="runFromKeyboard"
              >Run</button>
            </template>
          </AIPromptEditor>
          <FluentSlotList
            class="mt-1"
            :program="promptProgram"
            :suggestions="aiPromptEditorRef?.suggestions"
            @remove-slot="(s) => aiPromptEditorRef?.removeSlot(s)"
            @vary-slot="(s) => aiPromptEditorRef?.varySlot(s, s.kind)"
            @add="(a) => aiPromptEditorRef?.addSlot(a)"
            :slot-kind="(s) => aiPromptEditorRef?.slotKind(s) ?? Promise.resolve(null)"
          />
        </div>
        </Teleport>

        <!-- Params-card top row: the resolution trigger, a quiet ghost control
             (no box inside the card). New outputs (auto-markers,
             auto-delete) are a labelled group of their own on desktop, so they
             do not read as a second copy of the result's heart / bookmark /
             trash. Compact layouts (phone and fold) keep them in the sheet
             Run's long-press opens, with a settings glyph on Run while either is on and a New outputs row that opens that sheet. -->
        <div class="flex flex-wrap items-center gap-2 mb-5 coarse:mb-4 empty:hidden">
            <!-- Resolution picker: width/height tools, freeform or fixed list -->
            <ResolutionPicker
              v-if="allowedDimensions || (hasWidthHeight && !hasMegapixels)"
              class="!block w-full [&>button]:w-full [&>button>svg:last-child]:ml-auto"
              :policy="resolutionPolicy"
              :image="drivingImage"
              :has-image-input="!isFromScratch"
              :schema-props="parameterSchema?.properties"
              :size-style="outputsVideo ? 'tier' : 'mp'"
              :planned="!outputsVideo"
              @update:policy="setResolutionPolicy"
            />
            <!-- Megapixels picker (for tools with megapixels param) -->
            <MegapixelsPicker
              v-if="hasMegapixels"
              v-model="modelParams.megapixels"
            />
        </div>
        <!-- Lyrics (audio music tools): a second, prompt-like input. Sits right
             under the main prompt — the prompt is the production brief (genre,
             mood), the lyrics are the words sung. Bound to modelParams like the
             other special params; empty → instrumental / auto-written lyrics. -->
        <div v-if="hasLyrics" class="mb-5">
          <label class="block text-sm font-medium text-content mb-1.5">Lyrics</label>
          <textarea
            v-model="modelParams.lyrics"
            rows="5"
            placeholder="Optional lyrics. Use section tags like [Verse], [Chorus]. Leave empty for an instrumental or auto-written track."
            class="w-full rounded-lg border border-edge-subtle bg-overlay-faint px-3 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus:border-blue-500/50 resize-y"
          />
        </div>

        <!-- Page-level agent chat. Mounted unconditionally so its conversation
             survives layout switches: the bar under the controls, or a phone's
             agent sheet. -->
        <Teleport defer :to="drawerMode ? '#agent-dock-compact' : '#agent-dock'">
          <PromptAgentChat
            ref="agentChatRef"
            :prompt="globalPrefs.prompt"
            :has-prompt="hasPrompt"
            :active-skills="activeToolSkills"
            :project-id="projectScopeId"
            v-model:instructions="globalPrefs.agentInstructions"
          />
        </Teleport>

        <!-- Elements on this tool, above the slots and LoRAs they fill. -->
        <ToolElements v-if="elementsSupported" :project-id="projectScopeId" @view-media="openSingleImageSlideshow" />

        <!-- Media Input (images or videos, unified picker). In batch mode the slot
             collapses to a representative stack with a count; the same prep
             controls apply uniformly to every item. -->
        <MediaPicker
          v-if="mediaInputConfig && !hasMask"
          ref="mediaPickerRef"
          :model-value="mediaInputItems"
          @update:model-value="updateMediaInputItems"
          :accept="mediaInputConfig.accept"
          :min-items="mediaInputConfig.min"
          :max-items="mediaInputConfig.max"
          :reorderable="mediaInputConfig.reorderable"
          :label="mediaInputConfig.label"
          :description="mediaInputConfig.description"
          :slot-labels="slotLabelsForConfig(mediaInputConfig)"
          :controlnet-options="controlnetOptions"
          :batch-mode="globalPrefs.batchMode"
          :frame-mode-key="fullToolIdFromProps"
          :elements="elementRefsAllowed()"
          @view-media="openSingleImageSlideshow"
          @view-media-batch="openMediaBatchSlideshow"
          @suggest-resolution="onSuggestResolution"
          @suggest-aspect="onSuggestAspect"
          @explode="explodeBatch"
        />

        <!-- Additional visual reference sections. Reference-to-video models
             expose pictures and videos simultaneously; keeping them separate
             mirrors the model's per-type numbering and preserves reorder intent. -->
        <MediaPicker
          v-for="config in additionalVisualMediaInputConfigs"
          :key="config.paramKey"
          :model-value="mediaItemsForConfig(config)"
          @update:model-value="items => updateMediaItemsForConfig(config, items)"
          :accept="config.accept"
          :min-items="config.min"
          :max-items="config.max"
          :reorderable="config.reorderable"
          :label="config.label"
          :description="config.description"
          :slot-labels="slotLabelsForConfig(config)"
          :allow-sets="false"
          @view-media="openSingleImageSlideshow"
          @view-media-batch="openMediaBatchSlideshow"
        />

        <!-- Inpaint: Combined source image + Mask editor -->
        <MaskEditor
          ref="maskEditorRef"
          v-if="hasMask"
          :image="inpaintSourceImage"
          :mask-format="maskFormat"
          v-model="maskDataUrl"
          @update:image="handleInpaintImageUpdate"
          @expand="maskEditorModalOpen = true"
        />

        <!-- Inpaint reference images: extra refs beyond the inpaint target when
             the schema allows them (input_images max-items > 1). Sent after the
             target in input_images; the mask always applies to the target. -->
        <MediaPicker
          v-if="hasMask && inpaintRefConfig"
          :model-value="inpaintRefItems"
          @update:model-value="updateInpaintRefItems"
          accept="image"
          :min-items="inpaintRefConfig.min"
          :max-items="inpaintRefConfig.max"
          reorderable
          :label="inpaintRefConfig.label"
          :description="inpaintRefConfig.description"
          @view-media="openSingleImageSlideshow"
          @view-media-batch="openMediaBatchSlideshow"
        />

        <!-- Video Frame Images (for image-to-video). Same rich picker as ordinary
             reference images — prep, auto-resolution, drag-to-swap — but with named
             Start / End slots and a "same for both" loop shortcut. Slots are an
             ordered array: index 0 = start, index 1 = end (bridged to videoImages). -->
        <MediaPicker
          v-if="hasVideoFrames"
          ref="mediaPickerRef"
          :model-value="frameItems"
          @update:model-value="updateFrameItems"
          accept="image"
          :min-items="frameMinItems"
          :max-items="hasEndFrame ? 2 : 1"
          :reorderable="hasEndFrame"
          label="Reference frames"
          :slot-labels="hasEndFrame ? ['Start Frame', 'End Frame'] : ['Start Frame']"
          :frame-grab-defaults="hasEndFrame ? ['last', 'first'] : ['last']"
          :frame-mode-key="fullToolIdFromProps"
          :allow-sets="false"
          :controlnet-options="controlnetOptions"
          :disabled="frameConstraintState.disabled"
          :disabled-reason="frameConstraintState.reason"
          @view-media="openSingleImageSlideshow"
          @suggest-resolution="onSuggestResolution"
          @suggest-aspect="onSuggestAspect"
        />

        <!-- Reference audio: its own section, below the visual inputs — the
             picture is what the user picks first, and the clip (a driving track
             for lip-sync/avatar, or a voice sample for identity) reads as a
             qualifier on it rather than a peer of it. -->
        <MediaPicker
          v-if="audioInputConfig"
          :model-value="audioInputItems"
          @update:model-value="updateAudioInputItems"
          :accept="audioInputConfig.accept"
          :min-items="audioInputConfig.min"
          :max-items="audioInputConfig.max"
          :reorderable="audioInputConfig.reorderable"
          :label="audioInputConfig.label"
          :description="audioInputConfig.description"
          :slot-labels="referenceAudioSlotLabels"
        />

        <!-- Keyframes: stills or clips pinned at times on the output -->
        <KeyframesStrip
          v-if="keyframesConfig"
          :config="keyframesConfig"
          :model-value="keyframeItems"
          :duration="keyframesDuration"
          @update:model-value="items => (modelParams[keyframesConfig!.name] = items)"
          @view-media="openSingleImageSlideshow"
          @move-to-references="onKeyframeToReferences"
        />

        <!-- Video Parameters: Duration (for tools using duration param) -->
        <div v-if="hasDuration" class="mb-6">
          <div class="rounded-lg border border-edge-subtle bg-overlay-faint divide-y divide-white/[0.06]">
            <!-- Duration -->
            <div class="flex items-center justify-between gap-4 px-4 py-3">
              <div class="min-w-0 flex-1">
                <div class="text-sm font-medium text-content">Duration</div>
                <div class="text-xs text-content-muted mt-0.5">{{ outputsAudio ? 'Audio length in seconds' : 'Video length in seconds' }}</div>
              </div>
              <!-- Dropdown for fixed duration options -->
              <SettingsDropdown
                v-if="allowedDurations"
                :model-value="String(modelParams.duration || durationConfig.default)"
                @update:model-value="modelParams.duration = Number($event)"
                :options="allowedDurations.map((d: number) => ({ value: String(d), label: `${d}s` }))"
              />
              <!-- Slider for continuous range -->
              <div v-else class="flex min-w-0 w-[45%] max-w-[360px] flex-shrink-0 items-center justify-end gap-1.5">
                <input v-no-autocorrect
                  type="range"
                  v-model.number="modelParams.duration"
                  :min="durationConfig.min"
                  :max="durationConfig.max"
                  :step="durationConfig.step"
                  class="min-w-24 flex-1 h-1 bg-surface-raised rounded-full appearance-none cursor-pointer [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:w-3 [&::-webkit-slider-thumb]:h-3 [&::-webkit-slider-thumb]:bg-accent [&::-webkit-slider-thumb]:rounded-full"
                >
                <div class="text-sm text-content w-10 flex-shrink-0 text-right">{{ (modelParams.duration || durationConfig.default).toFixed(1) }}s</div>
              </div>
            </div>
            <!-- FPS (shown for comfyui tools that still expose fps) -->
            <div v-if="hasFps" class="flex items-center justify-between gap-4 px-4 py-3">
              <div class="w-[55%] flex-shrink-0">
                <div class="text-sm font-medium text-content">FPS</div>
                <div class="text-xs text-content-muted mt-0.5">Frames per second</div>
              </div>
              <SettingsDropdown
                :model-value="String(modelParams.fps)"
                @update:model-value="modelParams.fps = Number($event)"
                :options="fpsOptions.map((fps: number) => ({ value: String(fps), label: `${fps} fps` }))"
              />
            </div>
          </div>
        </div>

        <!-- Video Parameters: Frame Count + FPS (legacy, for VACE tools) -->
        <div v-else-if="hasFrameCount" class="mb-5">
          <div class="rounded-lg border border-edge-subtle bg-overlay-faint divide-y divide-white/[0.06]">
            <!-- Frame Count -->
            <div class="flex items-center justify-between gap-4 px-4 py-3">
              <div class="min-w-0 flex-1">
                <div class="text-sm font-medium text-content">Frame count</div>
                <div class="text-xs text-content-muted mt-0.5">Number of frames to generate</div>
              </div>
              <div class="flex min-w-0 w-[45%] max-w-[360px] flex-shrink-0 items-center justify-end gap-1.5">
                <input v-no-autocorrect
                  type="range"
                  v-model.number="modelParams.frameCount"
                  :min="frameCountConfig.min"
                  :max="frameCountConfig.max"
                  class="min-w-24 flex-1 h-1 bg-surface-raised rounded-full appearance-none cursor-pointer [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:w-3 [&::-webkit-slider-thumb]:h-3 [&::-webkit-slider-thumb]:bg-accent [&::-webkit-slider-thumb]:rounded-full"
                >
                <div class="text-center flex-shrink-0">
                  <div class="text-sm text-content">{{ modelParams.frameCount }}</div>
                  <div class="text-xs text-content-muted">~{{ estimatedDuration }}s</div>
                </div>
              </div>
            </div>
            <!-- FPS -->
            <div class="flex items-center justify-between gap-4 px-4 py-3">
              <div class="w-[55%] flex-shrink-0">
                <div class="text-sm font-medium text-content">FPS</div>
                <div class="text-xs text-content-muted mt-0.5">Frames per second</div>
              </div>
              <SettingsDropdown
                :model-value="String(modelParams.fps)"
                @update:model-value="modelParams.fps = Number($event)"
                :options="fpsOptions.map((fps: number) => ({ value: String(fps), label: `${fps} fps` }))"
              />
            </div>
          </div>
        </div>


        <!-- Upscale Resolution (for tools with x-control: "upscale_resolution") -->
        <UpscaleResolutionPicker
          v-if="showUpscalePicker"
          class="mb-5"
          :model-value="resolutionPickerValue"
          @update:model-value="onResolutionPickerUpdate"
          :input-width="inputImageWidth"
          :input-height="inputImageHeight"
          :support-scale-factor="hasScaleFactor"
          :support-resolution="hasUpscaleResolution"
          :scale-min="scaleFactorConstraints.min"
          :scale-max="scaleFactorConstraints.max"
          :scale-step="scaleFactorConstraints.step"
          :scale-allowed-values="scaleFactorConstraints.allowedValues"
        />


        <!-- LoRA Selection (for task types that support it) -->
        <LoraPoolPanel
          v-if="hasLoras"
          ref="loraPoolPanelRef"
          :tool-id="scopedToolId(fullToolIdFromProps)"
          :model-name="tool?.model || null"
          :available-loras="availableLoras"
          :is-refreshing="isRefreshingLoras"
          :is-uploading="isUploadingLora"
          :upload-progress="loraUploadProgress"
          :upload-file-name="loraUploadFileName"
          :upload-config="loraUploadConfig"
          :lora-notes="loraNotes"
          :verbatim-prompt="((globalPrefs.promptOptions?.autoImprove?.enabled && !runsDirect) || promptProgram.status.value !== 'off') && !rawMode ? null : (globalPrefs.prompt || '')"
          @refresh-loras="refreshLoras"
          @upload="uploadLora"
          @insert-trigger="insertTriggerWord"
        />

        <!-- Generic Parameters (dynamic from tool schema, grouped) -->
        <SchemaParamGroup
          :full-tool-id="fullToolIdFromProps"
          :groups="groupedGenericParams"
          :values="constraintValues"
          :is-group-collapsed="getGroupCollapsed"
          :on-toggle-group-collapsed="toggleGroupCollapsed"
          @update:param="(name, value) => { modelParams[name] = value }"
        />

        <!-- Post-processing chain (auto-runs after each generation when On).
             Not shown for audio tools — no audio post-processing chains exist. -->
        <PostProcessingPanel
          v-if="!outputsAudio"
          v-model:chain="toolChain"
          :current-tool-id="fullToolIdFromProps"
          :base-media-type="outputsVideo ? 'video' : 'image'"
        />

        <!-- New outputs: auto-markers and auto-delete, together and always
             visible. Distinct from the result's own heart / bookmark / trash. -->
        <AutoOutputRow
          :sheet="isCompact"
          :markers="jobsManager?.availableMarkers.value || []"
          v-model:auto-marker-ids="globalPrefs.autoMarkerIds"
          :auto-delete="autoDeleteDuration"
          @update:auto-delete="setAutoDeleteDuration"
          @configure="runControlRef?.openSheet()"
          :next-version="versionTarget?.nextVersion ?? null"
          :version-mode="versionMode"
          :version-locked="uiState.generateForeverMode"
          @update:version-mode="versionMode = $event"
        />

        <div v-if="submissionError" class="mt-6 p-3 bg-red-500/10 border border-red-500/30 rounded-md text-red-500 text-sm flex items-center justify-between gap-3">
          <span>{{ submissionError }}</span>
          <button
            v-if="isInsufficientBalanceCode(submissionErrorCode)"
            @click="connectStimmaCloudForSubmission"
            :disabled="submissionCloudConnecting"
            class="flex-shrink-0 rounded-full px-2.5 py-1 text-xs font-medium stimma-cloud-text border border-current/20 hover:border-current/40 transition-colors"
          >
            {{ submissionCloudConnecting ? 'Opening…' : isAuthenticated ? 'Add credits' : 'Open Settings' }}
          </button>
          <button
            v-else-if="isLlmSetupCode(submissionErrorCode)"
            @click="openChatModelSettings"
            class="flex-shrink-0 rounded-full px-2.5 py-1 text-xs font-medium border border-current/20 hover:border-current/40 transition-colors"
          >
            Connect AI
          </button>
        </div>
        </Teleport>
       </div>
       <!-- Keep the button and expanded dock below the scrolling controls.
            v-show keeps the Teleport target mounted. -->
       <div
         v-show="!llmUnconfigured"
         ref="agentCapsuleEl"
         class="relative flex-none"
         @focusout="onAgentFocusOut"
         @keydown="onAgentKeydown"
       >
         <button
           v-show="!agentOpen"
           type="button"
           class="mx-auto my-2 flex items-center gap-1.5 h-9 pl-3 pr-4 rounded-full border border-edge bg-surface-raised text-ctl text-content-secondary whitespace-nowrap hover:text-content transition-colors"
           @click="openAgent"
         >
           <AgentIcon class="w-icon-nav h-icon-nav" />
           Ask for a change
         </button>
         <div id="agent-dock" v-show="agentOpen" class="max-h-[60vh] overflow-y-auto border-t border-edge-subtle p-3"></div>
       </div>
       </div>
      </div>

      <!-- Draggable seam on the controls column's right edge. In Stage it sizes
           the sidebar against the hero; in Studio (hero collapsed to 0) it sits
           on the controls/queue boundary and drags the column split. Zero-width
           in the flex layout so it adds no gap or gray line; the drag zone is an
           overlay straddling the boundary. -->
      <div
        class="order-2 relative w-0 flex-none z-10 compact:hidden"
      >
        <div
          @pointerdown="layoutMode === 'stage' ? startStageResize($event) : startStudioResize($event)"
          class="group absolute inset-y-0 -left-1 w-2 cursor-col-resize"
          title="Drag to resize"
        >
          <!-- Thin fixed-width visual bar centered on the seam, so the highlight
               is a uniform rectangle regardless of the wider drag zone. -->
          <div
            class="absolute inset-y-0 left-1/2 -translate-x-1/2 w-0.5 group-hover:bg-blue-500/50 transition-colors"
            :class="{ 'bg-blue-500/50': stageResizing }"
          ></div>
        </div>
      </div>

      <!-- Hero (MIDDLE): always rendered as flex-1 between controls and queue.
           In Studio the controls (66.667%) + queue (33.333%) claim the full row,
           so the hero collapses to 0px and stays invisible; in Stage the columns
           shrink and the hero grows into the gap, revealing the current image.
           Stays mounted across the toggle so the matte/image tween smoothly. -->
      <div
        v-if="jobsManager"
        ref="heroBoxRef"
        class="order-3 flex-1 min-w-0 flex flex-col min-h-0 relative bg-matte overflow-hidden narrow:justify-center compact:order-1 compact:flex-1 compact:min-h-[96px] compact:!p-0 roomy:col-start-2 roomy:row-start-1 roomy:min-h-0 roomy:!px-page roomy:!pt-4 roomy:!pb-3"
        :class="layoutMode === 'stage' ? 'pt-3 px-4 pb-3' : 'p-0'"
        data-no-drawer-swipe
        @touchstart="heroSwipe.start($event)"
        @touchmove="heroSwipe.move($event)"
        @touchend="heroSwipe.end($event)"
        @touchcancel="heroSwipe.cancel()"
      >
        <!-- Live generation preview: the in-flight frames at full hero size.
             Presentation-only (raw <img> over an ephemeral blob: URL — never a
             slideshow item, no zoom/slideshow click). Chrome is just the
             hairline progress on the bottom edge; name/percent/cancel live on
             the strip's live tile. -->
        <div v-if="stageLiveShowing" class="relative flex-1 min-h-0 rounded-media overflow-hidden" :style="heroSwipeStyle">
          <LivePreviewImage :url="stageLiveProgress?.previewUrl || ''" contain />
          <div class="absolute inset-x-0 bottom-0 h-[2.5px] bg-white/10">
            <div
              v-if="stageLiveProgress?.progress != null"
              class="h-full bg-blue-500 transition-all duration-300"
              :style="{ width: `${Math.round((stageLiveProgress.progress || 0) * 100)}%` }"
            ></div>
          </div>
        </div>
        <!-- Empty state -->
        <div v-else-if="!stageCurrentJob && stageHasPending" class="flex-1 self-center flex flex-col items-center justify-center gap-3 text-content-muted">
          <Spinner size="lg" />
          <span class="text-sm">Generating…</span>
        </div>
        <!-- Never on screen during the layout width tween: it vanishes the
             instant a stage→studio toggle starts, and on studio→stage it
             waits for the space to finish expanding, then fades in
             (stageHeroSettled). Mid-tween it would reflow in the moving
             column. No leave transition — removal must be instant. -->
        <template v-else-if="!stageCurrentJob">
          <Transition
            enter-active-class="transition-opacity duration-300"
            enter-from-class="opacity-0"
          >
            <EmptyState
              v-if="stageHeroSettled"
              title="Make something wonderful"
              :subtitle="canSubmit ? 'Your creations will appear here.' : 'Add the required inputs, then create something.'"
            >
              <template #icon>
                <SparklesIcon class="w-6 h-6 text-content-muted" />
              </template>
              <template #action>
                <!-- Compact has Run in the dock; a second one here is noise. -->
                <div class="compact:hidden">
                <BatchRunButton
                  :batch-size="versioningNow ? 1 : uiState.batchSize"
                  :disabled="!canSubmit"
                  :is-mac="isMac"
                  :media-batch-count="globalPrefs.batchMode ? mediaInputItems.length : 0"
                  @run="submitJob"
                  @update:batch-size="uiState.batchSize = $event"
                  :single="versioningNow"
                />
                </div>
              </template>
            </EmptyState>
          </Transition>
        </template>

        <!-- Current generation (click → full slideshow at this image). No padding
             so the matte runs edge to edge. We bypass MediaImage's contain wrapper
             (which sizes to natural dimensions and shows whitespace when the image
             is smaller than the hero) by using cover mode with an !object-contain
             override on the img — fills the hero, then object-fit does the
             aspect-ratio work. Container forced transparent so the matte shows. -->
        <!-- The artwork and its action band share one centred column. Once the
             picture's natural size is known the frame shrinks to the artwork's
             bounds (contain, nothing cropped) and the band takes the same width,
             so the controls sit against the picture, not the viewport corners. -->
        <div
          v-else
          ref="heroColRef"
          class="min-h-0 flex flex-col items-center"
          :class="heroArt ? 'flex-none' : 'flex-1'"
          :style="heroSwipeStyle"
          @load.capture="onHeroMediaMeasure"
          @loadedmetadata.capture="onHeroMediaMeasure"
        >
        <div
          class="relative min-h-0 rounded-media overflow-hidden cursor-zoom-in"
          :class="heroArt ? 'flex-none' : 'flex-1 w-full'"
          :style="heroArt ? { width: `${heroArt.w}px`, height: `${heroArt.h}px` } : undefined"
          @click="!heroSwipe.suppressClick() && openSlideshow(stageCurrentJob)"
          title="Open in slideshow"
        >
          <!-- Video hero. Looping runs through MseLoopPlayback (same as the
               slideshow / queue tiles): repeated A/V fragments on one forward-
               moving timeline, so loop boundaries never seek. The controller
               owns src, so none is bound here; the poster carries the resting
               state until the first fragment plays. draggable + contextmenu
               live on the <video> itself — the element swallows the gesture
               before a wrapper's handler sees it. -->
          <div
            v-if="outputsVideo && stageCurrentHash"
            class="absolute inset-0"
          >
            <video
              ref="stageVideoRef"
              :poster="getThumbnailUrl(stageCurrentHash, 1024, { mode: 'fit' })"
              class="w-full h-full object-contain object-top compact:object-center"
              muted
              playsinline
              draggable="true"
              data-touch-drag
              @dragstart.stop="onHeroDragStart($event)"
              @dragend="handleHeroDragEnd"
              @contextmenu="handleStageContextMenu"
            />
          </div>
          <!-- Audio result: inline player. Stop click propagation so transport
               controls don't also trigger the slideshow zoom on the wrapper. -->
          <AudioPlayer
            v-else-if="outputsAudio && stageCurrentMediaId != null"
            :key="`tool-audio-${stageCurrentMediaId}`"
            :src="stageCurrentHash ? getMediaFileUrl(stageCurrentHash) : ''"
            :media-id="stageCurrentMediaId"
            class="w-full h-full cursor-default"
            @click.stop
          />
          <MediaImage
            v-else-if="stageCurrentMediaId != null"
            :media-id="stageCurrentMediaId"
            :thumbnail="false"
            :contain="false"
            container-class="w-full h-full !bg-transparent"
            img-class="!object-contain object-top compact:object-center !bg-none !bg-transparent"
            alt="Current generation"
          />
          <!-- Phone: the picture opens full screen by tap; this glyph says so.
               Black glass in a 44px target, top-right, like the slideshow's. -->
          <button
            v-if="isCompact && !stageLiveShowing"
            type="button"
            class="absolute right-0 top-0 z-10 flex h-11 w-11 items-center justify-center focus-visible:outline-none"
            title="Open in slideshow"
            aria-label="Open in slideshow"
            @click.stop="openSlideshow(stageCurrentJob)"
          >
            <span class="flex h-8 w-8 items-center justify-center rounded-md bg-black/55 text-white backdrop-blur-sm">
              <ArrowsPointingOutIcon class="h-icon-canvas w-icon-canvas" />
            </span>
          </button>
          <!-- Jump to newest (top-left, on the image) -->
          <button
            v-if="stageCurrentJob && !stageOnNewest && !stageLiveShowing"
            @click.stop="stageJumpToNewest()"
            class="absolute top-2 left-2 z-10 flex items-center gap-1.5 bg-black/55 backdrop-blur-sm text-white font-mono text-[11px] px-3 py-1.5 rounded hover:bg-black/70 transition-colors"
          >
            <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M12 19.5v-15m0 0-6.75 6.75M12 4.5l6.75 6.75" /></svg>
            Jump to newest
          </button>
        </div>

        <!-- Control bar beneath the image, the same order as a Studio tile: markers · auto-trash | time · volume · Fluent · remix · trash -->
        <div
          v-if="stageCurrentJob && !stageLiveShowing"
          data-keyboard-hides
          class="flex-none flex items-center gap-1.5 pt-2 compact:pt-1"
          :class="[!heroArt || (heroColSize && heroArt.barW >= heroColSize.w) ? 'compact:px-2' : '', heroArt ? '' : 'w-full']"
          :style="heroArt ? { width: `${heroArt.barW + 2 * heroBarBleed}px` } : undefined"
        >
          <template v-if="stageMarkers.length">
            <button
              v-for="marker in stageMarkers"
              :key="marker.id"
              @click.stop="handleToggleMarker({ mediaId: stageCurrentMediaId, assetId: stageCurrentJob.result_asset_id, marker })"
              :class="[RESULT_ACTION, stageHasMarker(marker.id) ? 'bg-overlay-light' : 'hover:bg-overlay-subtle hover:text-content']"
              :aria-pressed="stageHasMarker(marker.id)"
              :style="stageHasMarker(marker.id) ? { color: marker.color } : {}"
              :title="stageHasMarker(marker.id) ? `Remove ${marker.name}` : `Add ${marker.name}`"
            >
              <span class="w-icon-nav h-icon-nav flex items-center justify-center icon-container" :class="stageHasMarker(marker.id) ? '' : 'marker-glyph-off'" v-html="sanitizeSvg(marker.icon_svg)" />
            </button>
          </template>

          <!-- Auto-trash sits with the markers: something attached to the image, which you
               switch off (Keep) by clicking it. -->
          <button
            v-if="stageAutoDeleteTime"
            type="button"
            class="inline-flex h-9 flex-none items-center gap-1.5 rounded-md pl-1.5 pr-2 font-mono text-xs tabular-nums leading-none whitespace-nowrap text-amber-500 transition-colors duration-150 hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:h-11"
            :title="`Auto-trash in ${stageAutoDeleteTime} · click to keep`"
            :aria-label="`Auto-trash in ${stageAutoDeleteTime}. Keep`"
            data-keep-button
            @click.stop="keepAsset(stageCurrentJob.result_asset_id)"
          >
            <ClockIcon class="w-icon-nav h-icon-nav" aria-hidden="true" />
            {{ stageAutoDeleteTime }}
          </button>

          <!-- This result became its input's version N; click to save it as
               its own item instead. -->
          <button
            v-if="stageVersionNumber != null"
            type="button"
            data-testid="result-version"
            class="inline-flex h-9 flex-none items-center gap-1.5 rounded-md px-2 font-mono text-xs tabular-nums leading-none whitespace-nowrap text-accent-hi transition-colors duration-150 hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:h-11"
            :title="`Version ${stageVersionNumber} · click to save as its own item`"
            :aria-label="`Version ${stageVersionNumber}. Save as its own item`"
            @click.stop="splitVersion(stageCurrentJob.result_media_id)"
          >
            <Square2StackIcon class="w-icon-nav h-icon-nav" aria-hidden="true" />
            v{{ stageVersionNumber }}
          </button>

          <!-- A video's length: a plain fact, like the time on a library tile. -->
          <span
            v-if="stageVideoLength"
            class="inline-flex h-9 flex-none items-center px-2 font-mono text-xs tabular-nums leading-none text-content-tertiary coarse:h-11"
            data-testid="result-length"
          >{{ stageVideoLength }}</span>

          <span class="flex-1"></span>

          <!-- The one fact: generation time, a quiet mono readout; it opens the details,
               which the small caret says. -->
          <button
            @click.stop="showJobInfo(stageCurrentJob)"
            class="inline-flex h-9 items-center gap-1 rounded-md px-2 font-mono text-xs tabular-nums text-content-tertiary transition-colors duration-150 hover:bg-overlay-subtle hover:text-content coarse:min-h-11 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:min-h-11"
            title="Generation details"
            aria-label="Generation details"
          >
            <span v-if="stageGenerationTime">{{ stageGenerationTime }}s</span>
            <InformationCircleIcon v-else class="h-icon-inline w-icon-inline" aria-hidden="true" />
            <Caret class="opacity-70" />
          </button>
          <span class="w-px h-4 bg-edge-subtle" aria-hidden="true"></span>

          <div v-if="stageCurrentMediaId != null" class="flex gap-1">
            <VideoAuditionControl
              v-if="outputsVideo && stageHasAudio"
              scope="toolview"
              :active="stageAuditionActive"
              :progress="stageAuditionProgress"
              @toggle="toggleStageAudition"
              @click.stop
            />
            <!-- Fluent: use parts of what this image drew in the prompt. -->
            <button
              v-if="stageUse"
              type="button"
              :class="[RESULT_ACTION, useOpen?.stage ? 'bg-overlay-light text-content' : 'hover:bg-overlay-subtle hover:text-accent-hi']"
              title="Use in your prompt"
              aria-label="Use in your prompt"
              aria-haspopup="menu"
              data-use-button
              @click.stop="openUse(stageRun, $event.currentTarget as Element, true)"
            >
              <FluentIcon class="w-icon-nav h-icon-nav" />
            </button>
            <button
              @click.stop="handleRemixMedia(stageCurrentMediaId)"
              :class="[RESULT_ACTION, 'hover:bg-overlay-subtle hover:text-accent-hi']"
              title="Remix: load this image's settings"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-icon-nav h-icon-nav">
                <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 12c0-1.232-.046-2.453-.138-3.662a4.006 4.006 0 0 0-3.7-3.7 48.678 48.678 0 0 0-7.324 0 4.006 4.006 0 0 0-3.7 3.7c-.017.22-.032.441-.046.662M19.5 12l3-3m-3 3-3-3m-12 3c0 1.232.046 2.453.138 3.662a4.006 4.006 0 0 0 3.7 3.7 48.656 48.656 0 0 0 7.324 0 4.006 4.006 0 0 0 3.7-3.7c.017-.22.032-.441.046-.662M4.5 12l3 3m-3-3-3 3" />
              </svg>
            </button>
            <button
              @click.stop="handleTrashMedia({ mediaId: stageCurrentMediaId, assetId: stageCurrentJob.result_asset_id, permanent: isPermanentDeleteEvent($event) })"
              v-bind="stageTrashHoverHandlers"
              :class="[RESULT_ACTION, stageTrashArmed ? 'bg-red-600 text-white' : 'hover:bg-red-500/10 hover:text-red-400']"
              :title="stageTrashArmed ? 'Delete permanently' : 'Move to trash'"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-icon-nav h-icon-nav">
                <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
              </svg>
            </button>
          </div>
        </div>
        </div>
      </div>

      <!-- Queue rail (RIGHT): same JobsGrid in both modes — width tweens from
           33.333% (Studio: wide rail) to 160px (Stage: narrow strip alongside
           the hero). Click semantics differ: Studio opens the slideshow, Stage
           pins the thumbnail to the hero (current-media-id highlights it). -->
      <div
        v-if="jobsManager"
        ref="railBoxEl"
        data-keyboard-hides
        class="order-4 flex-none overflow-y-auto scrollbar-stable bg-matte border-l transition-[width,padding,border-color] duration-300 ease-out compact:order-2 compact:!w-full compact:h-[60px] compact:max-h-[60px] compact:!overflow-hidden compact:border-l-0 compact:border-t compact:border-surface compact:!px-2 compact:!py-0 roomy:col-start-2 roomy:row-start-2 roomy:!h-28 roomy:!max-h-28 roomy:!w-auto roomy:!pl-page roomy:!pr-0 roomy:!pt-0 roomy:!pb-2 roomy:border-t-0"
        :class="[
          layoutMode === 'stage' ? 'border-surface px-2 pt-3 pb-2' : 'border-transparent py-3 px-0 mb-3 roomy:mb-0',
          stageResizing ? '!transition-none' : '',
          // Phones: an empty strip is a dead band under the hero's own empty state.
          isCompact && allJobs.length === 0 && jobsManager.activeChainRuns.value.length === 0 ? '!hidden' : ''
        ]"
        :style="isCompact ? {} : { width: layoutMode === 'stage' ? '160px' : (100 - studioControlsPct) + '%' }"
      >
        <JobsGrid
          ref="jobsGridRef"
          :jobs="allJobs"
          empty-message=""
          :markers="jobsManager.availableMarkers.value"
          :media-hashes="jobsManager.mediaHashes.value"
          :media-has-alpha="jobsManager.mediaHasAlpha.value"
          :media-markers="jobsManager.mediaMarkers.value"
          :media-generation-times="jobsManager.mediaGenerationTimes.value"
          :media-durations="jobsManager.mediaDurations.value"
          :media-data="jobsManager.mediaData.value"
          :batch-jobs="jobsManager.batchJobs.value"
          :active-chain-runs="jobsManager.activeChainRuns.value"
          :job-progress="jobsManager.jobProgress.value"
          :is-video="outputsVideo"
          :is-audio="outputsAudio"
          :image-mode="isCompact || layoutMode === 'stage' ? 'cover' : uiState.imageMode"
          :current-media-id="layoutMode === 'stage' && !stageLiveShowing ? stageCurrentMediaId : null"
          :live-job-id="layoutMode === 'stage' && stageLiveShowing ? stageLiveJobId : null"
          :live-selectable="layoutMode === 'stage'"
          :preview-tiles="!!tool?.preview_frames && (outputsVideo ? videoPreviews : imagePreviews)"
          :fallback-aspect="currentAspectRatio"
          :tool-display-name="tool?.name"
          :compact-overlays="isCompact || layoutMode === 'stage'"
          :thumbnail-size="queueThumbnailSize"
          :slot-count="uiState.generateForeverMode ? foreverConcurrency : null"
          @job-click="handleQueueClick"
          @live-click="handleLiveClick"
          @toggle-marker="handleToggleMarker"
          @dismiss-job="dismissJob"
          @retry-job="retryJob"
          @cancel-job="cancelJob"
          @cancel-and-dismiss-batch="cancelAndDismissBatch"
          @dismiss-batch="dismissBatch"
          @retry-chain="jobsManager.retryChainRun"
          @dismiss-chain="jobsManager.dismissChainRun"
          @media-load-error="handleMediaLoadError"
          @show-job-info="showJobInfo"
          @trash-media="handleTrashMedia"
          @remix-media="handleRemixMedia"
        >
          <template #empty>
            <!-- Stage already has the hero CTA; keep its narrow queue rail
                 quiet. Mounts only after the stage→studio expansion settles,
                 then fades in (see layoutSettled); removal is instant. -->
            <Transition
              enter-active-class="transition-opacity duration-300"
              enter-from-class="opacity-0"
            >
              <EmptyState
                v-if="studioRailSettled"
                title="Make something wonderful"
                :subtitle="canSubmit ? 'Your creations will appear here.' : 'Add the required inputs, then create something.'"
              >
                <template #icon>
                  <SparklesIcon class="w-6 h-6 text-content-muted" />
                </template>
                <template #action>
                  <BatchRunButton
                    :batch-size="versioningNow ? 1 : uiState.batchSize"
                    :disabled="!canSubmit"
                    :is-mac="isMac"
                    :media-batch-count="globalPrefs.batchMode ? mediaInputItems.length : 0"
                    @run="submitJob"
                    @update:batch-size="uiState.batchSize = $event"
                    :single="versioningNow"
                  />
                </template>
              </EmptyState>
            </Transition>
          </template>
        </JobsGrid>
      </div>
      <!-- Roomy: the matte continues under the stacked media unit. -->
      <div class="hidden roomy:block roomy:col-start-2 roomy:row-start-3 bg-matte" aria-hidden="true"></div>
        </div>

        <!-- Compact: the drawer (prompt pinned, controls beneath) sits under the
             hero + queue strip, which stay visible at every height. ToolRunControl teleports into the compact header.
             The agent opens as a centred card from a floating button over the hero. -->
        <!-- heroReserve: the queue strip (60px) plus a slice of the hero stay
             on screen at full height, so the drawer never squeezes the strip.
             Roomy hides it rather than unmounting it: the controls teleport
             back into it on a fold, and a teleport needs its target present. -->
        <ToolDrawer v-if="isCompact" v-show="drawerMode" ref="toolDrawerRef" :initial="'half'" :half-fraction="allJobs.length === 0 ? 0.62 : 0.55" :hero-reserve="200" />
        <!-- Guarded by stageViewActive AND header ownership: KeepAlive keeps
             every tool instance alive, and a teleport left mounted would leave
             a second Run and Agent in the header (pushing the real ones off the
             screen) or in every other hub's header. Exactly one instance owns
             the header at a time (useCompactChrome). -->
        <Teleport v-if="isCompact && stageViewActive && ownsCompactHeader" to="#compact-header-actions" defer>
          <button
            v-if="!llmUnconfigured && drawerMode"
            type="button"
            class="w-11 h-11 flex items-center justify-center rounded-md border-none bg-transparent transition-colors"
            :class="compactAgentOpen ? 'text-content bg-overlay-subtle' : 'text-content-secondary'"
            aria-label="Agent"
            @click="compactAgentOpen = true"
          >
            <AgentIcon class="h-icon-canvas w-icon-canvas" />
          </button>
          <ToolRunControl
            ref="runControlRef"
            :output-destination="projectScopeId == null ? 'No project' : projectScopeName"
            :batch-size="uiState.batchSize"
            :can-submit="canSubmit"
            :forever-active="uiState.generateForeverMode"
            :concurrency="foreverConcurrencySetting"
            :idle-limit="foreverIdleLimit"
            :is-mac="isMac"
            @run="submitJob()"
            @update:batch-size="uiState.batchSize = $event"
            @start-forever="startForeverMode"
            @stop-forever="stopForeverMode"
            @update:concurrency="setForeverConcurrency($event)"
            @update:idle-limit="setForeverIdleLimit($event)"
            :output-settings="isCompact && !versioningNow"
            :single="versioningNow"
            :markers="jobsManager?.availableMarkers.value || []"
            :auto-marker-ids="globalPrefs.autoMarkerIds"
            :auto-delete="autoDeleteDuration"
            @update:auto-marker-ids="globalPrefs.autoMarkerIds = $event"
            @update:auto-delete="setAutoDeleteDuration"
          />
        </Teleport>
        <!-- Undocked agent on a phone: a second drawer layer over the tool
             drawer, in the kit sheet's dress (data-sheet-layer + .sheet-panel,
             so it swipes away like every sheet). Hand-built rather than the kit
             Sheet because that one unmounts when closed, and the agent's
             Teleport needs #agent-dock-compact to stay mounted. -->
        <Transition name="sheet">
          <div
            v-if="isCompact"
            v-show="compactAgentOpen"
            ref="agentSheetEl"
            data-sheet-layer
            data-escape-layer
            class="fixed inset-0 z-menu flex flex-col justify-end bg-overlay-backdrop"
            @click.self="compactAgentOpen = false"
          >
            <div
              role="dialog"
              aria-label="Agent"
              class="sheet-panel relative flex flex-col max-h-[calc(100dvh-var(--safe-top,0px)-3rem)] bg-surface border-t border-edge shadow-2xl pb-safe pl-safe pr-safe"
              style="border-radius: var(--sheet-radius) var(--sheet-radius) 0 0"
            >
              <div class="flex-none flex items-center justify-center" style="padding-top: var(--sheet-handle-top); height: var(--sheet-pad-top)" aria-hidden="true">
                <span class="rounded-full bg-overlay-light" style="width: var(--sheet-handle-w); height: var(--sheet-handle-h)"></span>
              </div>
              <div class="flex-none flex items-center gap-2 px-4 pb-1">
                <AgentIcon class="w-icon-nav h-icon-nav text-accent-hi" />
                <h2 class="text-[15px] font-semibold text-content">Agent</h2>
                <button type="button" class="ml-auto w-11 h-11 -mr-2 flex items-center justify-center rounded-md text-content-secondary border-none bg-transparent" aria-label="Close" @click="compactAgentOpen = false">
                  <svg class="w-icon-nav h-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" /></svg>
                </button>
              </div>
              <div id="agent-dock-compact" class="flex-1 min-h-0 overflow-y-auto overscroll-contain px-4 pb-4"></div>
            </div>
          </div>
        </Transition>
      </div>
    </template>

    <!-- Error Modal -->
    <JobErrorModal
      :show="showErrorModal"
      :job="activeErrorModalJob"
      @close="closeErrorModal"
      @retry="handleErrorModalRetry"
      @dismiss="handleErrorModalDismiss"
    />

    <!-- Info Modal -->
    <JobInfoModal
      :show="showInfoModal"
      :job="infoModalJob"
      :program-actions="programRunActionsFor"
      @close="closeInfoModal"
      @program-replay="replayProgramRun"
      @program-use="(run: any, at: Element) => openUse(run, at)"
    />

    <!-- Fluent: an image's Use in your prompt -->
    <UseFromImage :open="useOpen" :program="promptProgram" @close="useOpen = null" />

    <!-- Mask Editor Modal -->
    <MaskEditorModal
      v-model="maskEditorModalOpen"
      :image="inpaintSourceImage"
      :mask-data-url="maskDataUrl"
      :mask-format="maskFormat"
      @update:mask-data-url="maskDataUrl = $event"
      @update:image="handleInpaintImageUpdate"
    />

    <!-- Edit tool (frozen-flow tools) — settings + delete -->
    <FreezeToolDialog
      v-if="flowsEnabled"
      :show="editToolDialogOpen"
      :tool="editingToolRow"
      :flow-name="editingFlowName"
      :flow-output-names="editingFlowOutputNames"
      @cancel="editToolDialogOpen = false"
      @saved="onUserToolEdited"
      @deleted="onUserToolDeleted"
      @open-flow="onEditOpenBackingFlow"
    />

    <!-- Context Menu for queue images/videos -->
    <MediaContextMenu />

    <!-- Generic confirm modal (batch explode, etc.) -->
    <ConfirmModal
      :show="confirmModalState.show"
      :title="confirmModalState.title"
      :message="confirmModalState.message"
      :confirm-text="confirmModalState.confirmText"
      cancel-text="Cancel"
      @confirm="resolveConfirm(true)"
      @cancel="resolveConfirm(false)"
    />

    <!-- Unified Developer Mode LLM Debug Panel (Fluent, ToolView Agent, Prompt Improver) -->
    <ToolLlmDebugPanel
      v-if="devModeRef"
      :show="llmDebugOpen"
      :initial-tab="llmDebugTab"
      :program="promptProgram"
      :scope-key="promptAgentScopeKey"
      :profile-id="promptAgentProfileId"
      :agent="promptEditorAgent"
      @update:tab="(t) => { llmDebugTab = t }"
      @close="llmDebugOpen = false"
    />

    <!-- Debug: Copy tool JSON button (lower right) - dev mode only -->
    <button
      v-if="tool && devModeRef"
      @click="copyToolJson"
      class="absolute bottom-4 right-4 p-1.5 rounded text-content-muted hover:text-purple-500 hover:bg-purple-500/10 transition-colors z-10"
      title="Copy tool JSON"
    >
      <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-4 h-4">
        <path stroke-linecap="round" stroke-linejoin="round" d="M12 12.75c1.148 0 2.278.08 3.383.237 1.037.146 1.866.966 1.866 2.013 0 3.728-2.35 6.75-5.25 6.75S6.75 18.728 6.75 15c0-1.046.83-1.867 1.866-2.013A24.204 24.204 0 0 1 12 12.75Zm0 0c2.883 0 5.647.508 8.207 1.44a23.91 23.91 0 0 1-1.152 6.06M12 12.75c-2.883 0-5.647.508-8.208 1.44.125 2.104.52 4.136 1.153 6.06M12 12.75a2.25 2.25 0 0 0 2.248-2.354M12 12.75a2.25 2.25 0 0 1-2.248-2.354M12 8.25c.995 0 1.971-.08 2.922-.236.403-.066.74-.358.795-.762a3.778 3.778 0 0 0-.399-2.25M12 8.25c-.995 0-1.97-.08-2.922-.236-.402-.066-.74-.358-.795-.762a3.734 3.734 0 0 1 .4-2.253M12 8.25a2.25 2.25 0 0 0-2.248 2.146M12 8.25a2.25 2.25 0 0 1 2.248 2.146M8.683 5a6.032 6.032 0 0 1-1.155-1.002c.07-.63.27-1.222.574-1.747m.581 2.749A3.75 3.75 0 0 1 15.318 5m0 0c.427-.283.815-.62 1.155-.999a4.471 4.471 0 0 0-.575-1.752M4.921 6a24.048 24.048 0 0 0-.392 3.314c1.668.546 3.416.914 5.223 1.082M19.08 6c.205 1.08.337 2.187.392 3.314a23.882 23.882 0 0 1-5.223 1.082" />
      </svg>
    </button>
  </div>
</template>

<script setup lang="ts">
import { flowsEnabled } from '../composables/useExperimentalFlows'
import { ref, reactive, computed, onMounted, onUnmounted, onActivated, onDeactivated, onBeforeUnmount, watch, nextTick, provide } from 'vue'
import { consumeEscape, isTopmostEscapeLayer } from '../utils/escapeLayers'
import { useViewport } from '../composables/useViewport'
import { useLightDismiss } from '../composables/useLightDismiss'
import { claimCompactHeader, compactHeaderOwner, releaseCompactHeader, setCompactTitle } from '../composables/useCompactChrome'
import ToolDrawer from '../components/compact/ToolDrawer.vue'
import ToolRunControl from '../components/compact/ToolRunControl.vue'
import { createMobileKeepAwakeLease } from '../desktop/mobileBridge'
import { devModeRef, hidePricesRef } from '../appConfig'
import { usePromptMiniAgent } from '../composables/usePromptMiniAgent'
import { usePromptEditorUndo } from '../composables/usePromptEditorUndo'
import { PROMPT_EDITOR_AGENT_KEY, type PromptEditorAgent } from '../composables/promptEditorAgentKey'
import ToolLlmDebugPanel from '../components/generation/ToolLlmDebugPanel.vue'
import type { LlmDebugTab } from '../utils/llmDebugTrace'

defineOptions({
  name: 'ToolView'
})

// Props from route - fullToolId is the provider tool ID
const props = defineProps<{
  fullToolId: string
}>()

import { useRouter, useRoute } from 'vue-router'
import { formatClipLength } from '../utils/runTime'
import axios from 'axios'
import { ArchiveBoxIcon, ArrowsPointingOutIcon, BugAntIcon, PencilIcon, PhotoIcon, SparklesIcon, Square2StackIcon } from '@heroicons/vue/24/outline'
import { ClockIcon, InformationCircleIcon } from '@heroicons/vue/24/solid'
import FluentIcon from '../components/icons/FluentIcon.vue'
import { keepAsset } from '../utils/keepAsset'
import AgentIcon from '../components/icons/AgentIcon.vue'
import { pageHeaderClass } from '../components/ui/pageHeader'
import IconButton from '../components/ui/IconButton.vue'
import Caret from '../components/ui/Caret.vue'
import SlideshowBarButton from '../components/SlideshowBarButton.vue'
import { assetIdOf } from '../utils/assetIdentity'
import { expiresSoon } from '../utils/slideshowHostKeys'
import OverflowButton from '../components/ui/OverflowButton.vue'
import { useWebSocket } from '../composables/useWebSocket'
import { useRealtimeTopic } from '../composables/useRealtimeTopic'
import { useGenerationPreferences, FOREVER_CONCURRENCY_AUTO } from '../composables/useGenerationPreferences'
import { useWorkspaceTabs, toolInstanceScopedId, toolInstanceRoute } from '../composables/useWorkspaceTabs'
import { useStimpacksApi, type Skill } from '../composables/useStimpacksApi'
import { useGenerationJobs } from '../composables/useGenerationJobs'
import { useGenerationStatus } from '../composables/useGenerationStatus'
import {
  buildBasePayload,
  buildCapturedState,
  getPreUploadTasks,
  hasPromptFeature,
  type PayloadBuilderState,
  type PayloadBuilderConfig,
} from '../composables/useJobPayloadBuilder'
import { submitJobAsync, submitBatchJobAsync, submitMediaBatchJobAsync, BatchJobResponse } from '../composables/useSubmissionQueue'
import { createDragPreview, handleDragEnd as handleHeroDragEnd } from '../composables/useDragPreview'
import { useToolAutoDeleteDuration } from '../composables/useToolAutoDeleteDuration'
import { usePromptWarmPool } from '../composables/usePromptWarmPool'
import { useLoraNotes } from '../composables/useLoraNotes'
import { provideOwnerProject } from '../composables/useProjectScope'
import { useAgentModelAvailability } from '../composables/useAgentModelAvailability'
import { isInsufficientBalanceCode, isLlmSetupCode } from '../utils/llmErrorCodes'
import { useTabNavigation } from '../composables/useTabNavigation'
import Spinner from '../components/ui/Spinner.vue'
import Button from '../components/ui/Button.vue'
import EmptyState from '../components/EmptyState.vue'
import { useMediaApi } from '../composables/useMediaApi'
import { useAssetTrash } from '../composables/useAssetTrash'
import { isPermanentDeleteEvent, usePermanentDeleteHover } from '../composables/usePermanentDeleteModifier'
import { useExpirationClock } from '../composables/useExpirationClock'
import { useProvidersApi, type ProviderTool } from '../composables/useProvidersApi'
import { useToolState, type ToolState } from '../composables/useToolState'
import { usePresetsApi } from '../composables/usePresetsApi'
import { useToolSchemaFeatures } from '../composables/useToolSchemaFeatures'
import type { MediaInputConfig } from '../composables/useToolSchemaFeatures'
import { useVideoFrameExtraction, type FramePosition } from '../composables/useVideoFrameExtraction'
import { useTelemetry } from '../composables/useTelemetry'
import { copyToClipboard } from '../utils/clipboard'
import { makeGlobalKey, makeToolDbKey, makeToolProfileKey } from '../utils/storageKeys'
import { mergeSlotItems } from '../utils/toolInputSlots'
import { snapDimsToGrid as snapDimsToSchemaGrid } from '../utils/resolutionControls'
import { nearestAllowed } from '../utils/sizing'
import { getBlob, putBlob, deleteBlob } from '../utils/syncedBlobs'
import { evictDeletedMediaFromToolState, extractDeletionIds } from '../utils/toolMediaEviction'
import { docKeyFor, isServerMode, onNamespaceChange, syncedStorage } from '../utils/workspaceStore'
import { whenWorkspaceReady } from '../utils/workspaceBoot'
import { convertMaskDataUrl } from '../utils/maskFormat'
import { getToolDefaults } from '../utils/generationDefaults'
import { createSlideshowSwipe } from '../utils/slideshowSwipe'
import { isDrawerEdgeTouch } from '../utils/drawerGesture'
import { parseGenerationConfig, hopCarriedParams, type GenerationConfigUpdate } from '../utils/parseGenerationConfig'
import type { PromptMetadata } from '../types/generationMetadata'
import { STIMMA_TOOL_PROVIDER_DISPLAY_NAME, isStimmaCloudTool as isStimmaCloud } from '../utils/stimmaCloud'
import { sanitizeSvg } from '../utils/sanitizeHtml'
import { formatTaskTypeLabel } from '../utils/taskTypeIcons'
import { validateTaskType } from '../utils/taskTypeValidation'
import { isMiniMaxH3VideoModel } from '../utils/promptModel'
import { addToast, removeToast } from '../composables/useToasts'
import SlideshowMode from '../components/SlideshowMode.vue'
import CompareMode from '../components/CompareMode.vue'
import { useCompare } from '../composables/useCompare'
import ResolutionPicker from '../components/ResolutionPicker.vue'
import {
  resolveResolution,
  defaultResolutionPolicy,
  policyWithDims,
  policyFromLegacyLocks,
  carriedPolicy,
  applyCarriedPolicy,
  nearestRatio,
  tierGroups,
  type ResolutionPolicy,
  type ImageDims,
} from '../utils/resolutionPolicy'
import AutoOutputRow from '../components/generation/AutoOutputRow.vue'
import { RESULT_TRASH_TARGET, useSaveAsVersion } from '../composables/useSaveAsVersion'
import { hasPendingEditorSaves, onEditorSaved, settleEditorEdits, type EditorSave } from '../imageEditor/stack/editorSaves'
import { followEditorSaves } from '../imageEditor/stack/followEditorSaves'
import ForeverModeButton from '../components/ForeverModeButton.vue'
import BatchRunButton from '../components/BatchRunButton.vue'
import ConnectionError from '../components/ConnectionError.vue'
import { MediaContextMenu, MediaImage } from '../components/media'
import { AudioPlayer, VideoAuditionControl } from '../components/viewers'
import { useScopedVideoPlayback, useManagedMediaElement } from '../composables/useMediaPlayback'
import { useMediaContextMenu, useMediaMenuAction } from '../composables/useMediaContextMenu'
import { RESULT_USE } from '../composables/resultUse'
import { MseLoopPlayback } from '../utils/mseLoopPlayback'
import { shouldPlayStageVideo } from '../utils/stageVideoPlayback'
import { mobileAutoplayAllowed } from '../composables/useMobilePlaybackLifecycle'
import {
  AIPromptEditor,
  JobErrorModal,
  JobInfoModal,
  LoraPoolPanel,
  MaskEditor,
  MaskEditorModal,
  MediaPicker,
  PresetPicker,
  MegapixelsPicker,
  UpscaleResolutionPicker
} from '../components/generation'
import type { MediaItem } from '../components/generation/MediaPicker.vue'
import KeyframesStrip from '../components/generation/KeyframesStrip.vue'
import { fromWire as keyframesFromWire, keyframesProblems, type KeyframeItem } from '../utils/keyframes'
import ConfirmModal from '../components/ConfirmModal.vue'
import HopToToolMenu from '../components/HopToToolMenu.vue'
import ToolIcon from '../components/tools/ToolIcon.vue'
import FreezeToolDialog from '../components/flow/FreezeToolDialog.vue'
import { useFlowsApi } from '../composables/useFlowsApi'
import LivePreviewImage from '../components/generation/LivePreviewImage.vue'
import { imagePreviewsRef as imagePreviews, videoPreviewsRef as videoPreviews } from '../appConfig'
import PostProcessingPanel from '../components/generation/postprocessing/PostProcessingPanel.vue'
import SchemaParamGroup from '../components/generation/SchemaParamGroup.vue'
import { resolveParamConstraints } from '../utils/paramConstraints'
import { CHAIN_TOOL_TASK_TYPES, defaultInsertIndex, emptyChain, mergeRecordedChain, newStepId, normalizeChain, stepInputMedia, stepAcceptedMedia, toRecordedSteps, type ChainStep, type PostProcessingChain } from '../utils/postProcessingChain'
import { CHAIN_FILTER_DEFS, getChainFilterDef, getChainFilterDefaults } from '../utils/filterDefs'
import RemixBanner from '../components/generation/RemixBanner.vue'
import PromptAgentChat from '../components/generation/PromptAgentChat.vue'
import JobsGrid from '../components/generation/JobsGrid.vue'
import SettingsDropdown from '../components/ui/SettingsDropdown.vue'
import { getApiBase, isDesktop } from '../apiConfig'
import { getCurrentProfileId } from '../composables/useProfile'
import { getCachedPin } from '../composables/usePinLock'
import { useAuth } from '../composables/useAuth'
import { useCloudAccount } from '../composables/useCloudAccount'

const API_BASE = '/api'
const router = useRouter()
const route = useRoute()
const { isCompact, isRoomy, isCoarsePointer, keyboardSlid } = useViewport()
// Phone layouts: a narrow phone gets the bottom drawer; a roomy one (an
// unfolded foldable) gets side-by-side columns like the desktop.
const roomyTool = computed(() => isCompact.value && isRoomy.value)
const drawerMode = computed(() => isCompact.value && !isRoomy.value)
// The agent folds back to the button when
// focus leaves it with nothing typed, nothing running and settings closed.
const agentOpen = ref(false)
/** Run beside the prompt: put the keyboard away so the picture is in view as it arrives. */
function runFromKeyboard() {
  ;(document.activeElement as HTMLElement | null)?.blur?.()
  submitJob()
}
const agentCapsuleEl = ref<HTMLElement | null>(null)
const agentChatRef = ref<InstanceType<typeof PromptAgentChat> | null>(null)
function openAgent() {
  agentOpen.value = true
  nextTick(() => agentChatRef.value?.focus())
}
function foldAgentIfIdle() {
  if (agentOpen.value && (agentChatRef.value?.isIdle() ?? true)) agentOpen.value = false
}
// The skills menu the bar opens renders in <body>, and counts as inside.
function outsideAgent(node: Node | null) {
  if (!node || agentCapsuleEl.value?.contains(node)) return false
  return !(node instanceof Element && node.closest('[data-skills-menu]'))
}
// Tabbing away folds it; pointer presses are handled below, since a press on
// plain text inside the bar blurs the field too.
function onAgentFocusOut(e: FocusEvent) {
  if (outsideAgent(e.relatedTarget as Node | null)) foldAgentIfIdle()
}
function onPointerDownWhileAgentOpen(e: PointerEvent) {
  if (outsideAgent(e.target as Node | null)) foldAgentIfIdle()
}
watch(agentOpen, (open) => {
  if (open) window.addEventListener('pointerdown', onPointerDownWhileAgentOpen, true)
  else window.removeEventListener('pointerdown', onPointerDownWhileAgentOpen, true)
})
onUnmounted(() => window.removeEventListener('pointerdown', onPointerDownWhileAgentOpen, true))
function onAgentKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape' || e.defaultPrevented || !agentOpen.value) return
  if (!(agentChatRef.value?.isIdle() ?? true)) return
  e.preventDefault()
  agentOpen.value = false
  ;(document.activeElement as HTMLElement | null)?.blur()
}
// Phones keep the agent behind the header button, in a sheet.
const compactAgentOpen = ref(false)
// Unfolding moves the agent into the controls; the sheet would be left empty.
watch(drawerMode, (drawer) => { if (!drawer) compactAgentOpen.value = false })
const agentSheetEl = ref<HTMLElement | null>(null)
function onAgentSheetKeydown(e: KeyboardEvent) {
  if (!e.defaultPrevented && e.key === 'Escape' && isTopmostEscapeLayer(agentSheetEl.value)) {
    consumeEscape(e)
    compactAgentOpen.value = false
  }
}
watch(compactAgentOpen, (open) => {
  if (open) window.addEventListener('keydown', onAgentSheetKeydown)
  else window.removeEventListener('keydown', onAgentSheetKeydown)
})
onUnmounted(() => window.removeEventListener('keydown', onAgentSheetKeydown))
const toolDrawerRef = ref<InstanceType<typeof ToolDrawer> | null>(null)
const runControlRef = ref<InstanceType<typeof ToolRunControl> | null>(null)
const { isAuthenticated } = useAuth()
const { cloudBaseUrl, ensureCloudBaseUrl } = useCloudAccount()
// A session owns its destination for its whole lifetime, including queued runs.
const projectScopeId = ref((() => {
  const raw = route.query.project_id
  if (raw == null) return null
  const value = Array.isArray(raw) ? raw[0] : raw
  const parsed = parseInt(String(value), 10)
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null
})())
// Uploads into this tab's inputs (slots, mask editor) land in its project.
provideOwnerProject(projectScopeId)
// Instance discriminator — injected on every tool route by the router guard.
// Fixed for this component's lifetime (the KeepAlive key includes it, so a
// different instance mounts a different ToolView).
const instanceScopeId = (() => {
  const raw = route.query.instance
  if (raw == null) return null
  const value = Array.isArray(raw) ? raw[0] : raw
  return value ? String(value) : null
})()
// Layout mode: 'stage' = current image primary with controls demoted to a rail
// (default), 'studio' = controls primary. Persisted per-tool via uiState
// (makeToolProfileKey 'ui'), like imageMode — see useGenerationPreferences.
const layoutMode = computed<'studio' | 'stage'>({
  get: () => uiState.value.layoutMode,
  set: (v) => { uiState.value.layoutMode = v }
})
const queueThumbnailSize = computed(() => layoutMode.value === 'stage' ? 512 : 1024)

// Stage hero state. The hero shows the newest completed generation and follows
// new arrivals, unless the user has navigated/pinned to an older one (via ←/→ or
// by clicking a thumbnail in the queue strip). null pin = follow newest.
const stagePinnedMediaId = ref<number | null>(null)
const stageMenuOpen = ref(false)
const stageMenuEl = ref<HTMLElement | null>(null)
useLightDismiss({
  isOpen: () => stageMenuOpen.value,
  inside: () => [stageMenuEl.value],
  close: () => { stageMenuOpen.value = false },
})

// Live-preview hero: the processing job whose in-flight diffusion preview the
// hero shows full-size. Set by follow-on-generate (job starts sampling while
// the user is following newest) or by clicking the live tile in the strip.
// The live view is presentation-only — never a slideshow/history item; when
// the job settles the hero hands back to the normal pin/follow path.
const stageLiveJobId = ref<number | null>(null)
function clearStageLive() {
  stageLiveJobId.value = null
}

// Stage hero video sound: always loops muted; sound is a one-shot "audition"
// event, not a persistent mute state. A user-initiated staging (pin, arrow
// nav, jump-to-newest) gets one audible pass from the start of the clip, then
// fades back to the muted loop; the speaker button replays a pass on demand.
// Background arrivals land muted. The audition volume level is its own
// persisted channel (profile + 'toolview' scoped), independent of the
// slideshow's video channel. Registering the element gives it
// audible-exclusivity and ghost prevention; volume is a DOM property so it's
// applied via watcher.
const stageVideoRef = ref<HTMLVideoElement | null>(null)
const stageViewActive = ref(true)
// Header ownership on compact: claimed on activation, released on deactivation
// and unmount, so at most one ToolView's Run/Agent controls sit in the header.
const compactHeaderToken = Symbol('tool-view')
const ownsCompactHeader = computed(() => compactHeaderOwner.value === compactHeaderToken)
const stageWindowFocused = ref(typeof document === 'undefined' ? true : document.hasFocus())
// Fade length at the end of an audible pass, so the return to the muted loop
// doesn't read as a glitch. The volume floor keeps a slider dragged to the
// bottom from turning "play sound once" into a silent no-op.
const AUDITION_FADE_S = 0.15
const AUDITION_MIN_VOLUME = 0.05
const { volume: videoVolume } = useScopedVideoPlayback('toolview')
useManagedMediaElement(stageVideoRef)
watch([stageVideoRef, videoVolume], ([el, vol]) => {
  if (el) el.volume = Math.max(AUDITION_MIN_VOLUME, vol as number)
}, { immediate: true })

const stageHasAudio = ref(false)
const stageAuditionActive = ref(false)
const stageAuditionProgress = ref(0)
let stageAuditionRaf: number | null = null
// Media id whose next ready playback gets the free audible pass — set only by
// user-initiated staging, so background arrivals never start sound unprompted.
let pendingAuditionMediaId: number | null = null

function auditionVolume(): number {
  return Math.max(AUDITION_MIN_VOLUME, videoVolume.value)
}

function stopStageAudition() {
  if (stageAuditionRaf != null) {
    cancelAnimationFrame(stageAuditionRaf)
    stageAuditionRaf = null
  }
  if (!stageAuditionActive.value) return
  stageAuditionActive.value = false
  stageAuditionProgress.value = 0
  const el = stageVideoRef.value
  if (el) {
    el.muted = true
    el.volume = auditionVolume()
  }
}

function startStageAudition() {
  const el = stageVideoRef.value
  const playback = stageMsePlayback
  const duration = playback?.duration > 0
    ? playback.duration
    : (stageNativePlayback && Number.isFinite(el?.duration) ? el!.duration : 0)
  if (!el || !(duration > 0) || !stageHasAudio.value) return
  if (!stageVideoIsForeground()) return
  stopStageAudition()
  // Audio joined mid-loop is useless for judging the clip — always restart.
  if (playback) playback.seekLogical(0)
  else el.currentTime = 0
  el.volume = auditionVolume()
  el.muted = false
  stageAuditionActive.value = true
  stageAuditionProgress.value = 0
  void el.play().catch(() => {})
  let lastLogical = 0
  const tick = () => {
    if (!stageAuditionActive.value) return
    if (stageMsePlayback !== playback || stageVideoRef.value !== el) {
      stopStageAudition()
      return
    }
    const logical = playback?.logicalCurrentTime ?? el.currentTime
    if (logical < lastLogical - 0.05) {
      // Wrapped past the loop boundary: the pass is over.
      stopStageAudition()
      return
    }
    lastLogical = Math.max(lastLogical, logical)
    stageAuditionProgress.value = Math.min(1, logical / duration)
    const remaining = duration - logical
    if (remaining < AUDITION_FADE_S) {
      el.volume = auditionVolume() * Math.max(0, remaining / AUDITION_FADE_S)
    }
    stageAuditionRaf = requestAnimationFrame(tick)
  }
  stageAuditionRaf = requestAnimationFrame(tick)
}

function toggleStageAudition() {
  if (stageAuditionActive.value) stopStageAudition()
  else startStageAudition()
}

// A user-initiated staging of a different clip earns the free audible pass;
// the pass starts when that clip's playback reports ready (and has audio).
function requestStageAudition(mediaId: number | null | undefined) {
  if (mediaId == null || mediaId === stageCurrentMediaId.value) return
  pendingAuditionMediaId = mediaId
}

// Width of the Stage controls sidebar, draggable via the seam. Default is ~20%
// wider than the old fixed 380px. Session-local (not persisted yet).
const stageControlsWidth = ref(456)
const stageResizing = ref(false)
let stageResizeStartX = 0
let stageResizeStartW = 0
function onStageResize(e: PointerEvent) {
  stageControlsWidth.value = Math.max(456, Math.min(760, stageResizeStartW + (e.clientX - stageResizeStartX)))
}
function endStageResize() {
  stageResizing.value = false
  window.removeEventListener('pointermove', onStageResize)
  window.removeEventListener('pointerup', endStageResize)
}
function startStageResize(e: PointerEvent) {
  stageResizing.value = true
  stageResizeStartX = e.clientX
  stageResizeStartW = stageControlsWidth.value
  window.addEventListener('pointermove', onStageResize)
  window.addEventListener('pointerup', endStageResize)
  e.preventDefault()
}

// Studio: the same seam drags the controls/queue split, tracked as a percent
// of the columns row so the layout keeps its proportional behavior on window
// resize. Session-local, like the Stage width. stageResizing doubles as the
// transition suppressor for both drags.
const columnsRowEl = ref<HTMLElement | null>(null)
const studioControlsPct = ref(66.6667)
let studioResizeStartX = 0
let studioResizeStartPct = 0
let studioRowWidth = 1
function onStudioResize(e: PointerEvent) {
  const deltaPct = ((e.clientX - studioResizeStartX) / studioRowWidth) * 100
  studioControlsPct.value = Math.max(35, Math.min(80, studioResizeStartPct + deltaPct))
}
function endStudioResize() {
  stageResizing.value = false
  window.removeEventListener('pointermove', onStudioResize)
  window.removeEventListener('pointerup', endStudioResize)
}
function startStudioResize(e: PointerEvent) {
  stageResizing.value = true
  studioResizeStartX = e.clientX
  studioResizeStartPct = studioControlsPct.value
  studioRowWidth = columnsRowEl.value?.clientWidth || 1
  window.addEventListener('pointermove', onStudioResize)
  window.addEventListener('pointerup', endStudioResize)
  e.preventDefault()
}
function generationJobParams(job: any): any {
  if (!job?.parameters) return null
  try { return JSON.parse(job.parameters) } catch { return null }
}

function isMediaBatchJob(job: any): boolean {
  return !!generationJobParams(job)?._batch_presentation_only
}

function generationBatchIndex(job: any): number {
  const value = generationJobParams(job)?._batch_index
  return Number.isFinite(value) ? Number(value) : Number.MAX_SAFE_INTEGER
}

function isVisibleStageJob(job: any): boolean {
  if (!job || job.status !== 'completed' || !job.result_media_id) return false
  return !!jobsManager?.mediaHashes.value?.[job.result_media_id]
}

function isMediaBatchComplete(batch: any): boolean {
  const jobs = batch?.jobs || []
  const total = batch?.total || jobs.length
  if (jobs.length < total) return false
  return jobs.length > 0 && jobs.every((job: any) =>
    job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled'
  )
}

// Stage navigation follows the visible rail reading order. Media-batch members
// are ordered by the backend's _batch_index, matching the source reference order,
// instead of completion time.
const stageCompletedJobs = computed<any[]>(() => {
  if (!jobsManager) return []

  const batchGroups = Object.values(jobsManager.batchJobs.value || {})
    .filter((batch: any) => (batch.jobs || []).some(isMediaBatchJob))
  const mediaBatchIds = new Set(batchGroups.map((batch: any) => batch.batch_id))
  const jobsInMediaBatch = new Set<number>()
  for (const batch of batchGroups as any[]) {
    for (const job of batch.jobs || []) jobsInMediaBatch.add(job.id)
  }

  const sortJobsInBatch = (jobs: any[]) => [...jobs]
    .filter(isVisibleStageJob)
    .sort((a, b) => {
      const byIndex = generationBatchIndex(a) - generationBatchIndex(b)
      if (byIndex !== 0) return byIndex
      return a.id - b.id
    })

  const activeBatchItems = batchGroups
    .filter((batch: any) => !isMediaBatchComplete(batch))
    .map((batch: any) => ({
      timestamp: new Date((batch.jobs || [])[0]?.created_at || Date.now()).getTime(),
      jobs: sortJobsInBatch(batch.jobs || []),
    }))
    .filter(item => item.jobs.length > 0)
    .sort((a, b) => b.timestamp - a.timestamp)

  const completedItems: Array<{ timestamp: number, jobs: any[] }> = []
  for (const batch of batchGroups as any[]) {
    if (!isMediaBatchComplete(batch)) continue
    const jobs = sortJobsInBatch(batch.jobs || [])
    if (jobs.length === 0) continue
    const latestCompleted = jobs.reduce((latest: number, job: any) =>
      Math.max(latest, new Date(job.completed_at || job.created_at || 0).getTime()), 0)
    completedItems.push({ timestamp: latestCompleted, jobs })
  }

  for (const job of jobsManager.sortedCompletedJobs.value || []) {
    if (jobsInMediaBatch.has(job.id)) continue
    if (job.batch_id && mediaBatchIds.has(job.batch_id)) continue
    if (!isVisibleStageJob(job)) continue
    completedItems.push({
      timestamp: new Date(job.completed_at || job.created_at || 0).getTime(),
      jobs: [job],
    })
  }

  completedItems.sort((a, b) => b.timestamp - a.timestamp)
  return [...activeBatchItems, ...completedItems].flatMap(item => item.jobs)
})
const stageHasPending = computed(() =>
  (allJobs.value || []).some((j: any) => ['enhancing', 'queued', 'assigned', 'processing'].includes(j.status))
)
const stageCurrentJob = computed<any | null>(() => {
  const list = stageCompletedJobs.value
  if (!list.length) return null
  if (stagePinnedMediaId.value != null) {
    const found = list.find((j: any) => j.result_media_id === stagePinnedMediaId.value)
    if (found) return found
  }
  return list[0] // newest
})
const stageCurrentMediaId = computed<number | null>(() => stageCurrentJob.value?.result_media_id ?? null)
const stageCurrentHash = computed<string | null>(() =>
  stageCurrentMediaId.value != null ? (jobsManager?.mediaHashes.value?.[stageCurrentMediaId.value] ?? null) : null
)
// Shape for placeholder tiles with no resolution of their own: the tool's
// currently selected output size.
const currentAspectRatio = computed<string | null>(() => {
  const w = Number(modelParams.value?.width)
  const h = Number(modelParams.value?.height)
  return Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0 ? `${w} / ${h}` : null
})

const stageLiveJob = computed<any | null>(() => {
  if (stageLiveJobId.value == null) return null
  return (jobsManager?.jobs.value || []).find(
    (j: any) => j.id === stageLiveJobId.value && j.status === 'processing'
  ) || null
})
const stageLiveProgress = computed<{ progress?: number, previewUrl?: string | null } | null>(() => {
  const id = stageLiveJobId.value
  return id != null ? (jobsManager?.jobProgress.value?.[id] ?? null) : null
})
// The hero switches to the live preview only once frames actually exist — the
// current image stays up through model load / VAE encode.
const stageLiveShowing = computed(() =>
  layoutMode.value === 'stage' && !!stageLiveJob.value && !!stageLiveProgress.value?.previewUrl
)

function onHeroDragStart(event: DragEvent) {
  const mediaId = stageCurrentMediaId.value
  if (mediaId == null) return
  createDragPreview(event, getThumbnailUrl(mediaId, 128), mediaId, undefined, true)
}

// Seamless looping via MSE, mirroring the slideshow. The controller owns the
// element's src; if preparation fails (unsupported codec, fetch error), fall
// back to plain src playback with the element's native loop.
let stageMsePlayback: MseLoopPlayback | null = null
let stageNativePlayback = false
let clearStageNativeListeners: (() => void) | null = null
function stageVideoIsForeground(): boolean {
  return mobileAutoplayAllowed.value && shouldPlayStageVideo({
    viewActive: stageViewActive.value,
    layoutMode: layoutMode.value,
    slideshowActive: slideshowState.active,
    compareActive: compareState.active,
    documentVisible: typeof document === 'undefined' || document.visibilityState === 'visible',
    windowFocused: stageWindowFocused.value,
  })
}

function syncStageVideoPlayback() {
  const element = stageVideoRef.value
  if (!element) return
  if (stageVideoIsForeground()) {
    void element.play().catch(() => {})
  } else {
    // Losing the foreground ends any audible pass rather than suspending it —
    // resuming with sound later would be a surprise.
    stopStageAudition()
    element.pause()
  }
}

function updateStageWindowFocus() {
  stageWindowFocused.value = document.visibilityState === 'visible' && document.hasFocus()
  syncStageVideoPlayback()
}

function destroyStageMsePlayback() {
  clearStageNativeListeners?.()
  clearStageNativeListeners = null
  stageNativePlayback = false
  stageMsePlayback?.destroy()
  stageMsePlayback = null
}
// Registered in onMounted, not setup: watch() evaluates its sources eagerly,
// and stageCurrentHash's computed chain reads jobsManager, which is declared
// further down — evaluating it during setup is a TDZ ReferenceError.
onMounted(() => {
  watch([stageVideoRef, stageCurrentHash], ([element, fileHash]) => {
    destroyStageMsePlayback()
    stopStageAudition()
    const media = stageCurrentMediaId.value != null
      ? jobsManager?.mediaData.value?.[stageCurrentMediaId.value]
      : null
    stageHasAudio.value = Boolean(media?.audio_channels || media?.audio_codec)
    // A pending free pass is only honored by the clip it was requested for.
    if (pendingAuditionMediaId != null && pendingAuditionMediaId !== stageCurrentMediaId.value) {
      pendingAuditionMediaId = null
    }
    if (!element || !fileHash) return
    element.muted = true
    element.volume = auditionVolume()
    const playback = new MseLoopPlayback(element, getMseLoopUrls(fileHash), {
      shouldPlay: stageVideoIsForeground,
      onReady: (pb: MseLoopPlayback) => {
        if (stageMsePlayback !== playback) return
        stageHasAudio.value = Boolean(pb.hasAudio)
        if (pendingAuditionMediaId != null && pendingAuditionMediaId === stageCurrentMediaId.value) {
          pendingAuditionMediaId = null
          startStageAudition()
        }
      },
      onError: (error: unknown) => {
        if (stageMsePlayback !== playback) return
        console.warn('[ToolView] Seamless video playback failed, falling back to native loop:', error)
        playback.destroy()
        stageMsePlayback = null
        stageNativePlayback = true
        // Generation metadata also depends on ffprobe, so the same failure can
        // leave audio_channels/audio_codec empty. The original video may still
        // have sound (for example provider-generated H.264/AAC); keep the
        // audition control available in the degraded native path.
        stageHasAudio.value = true
        const onLoadedMetadata = () => {
          if (!stageNativePlayback || stageVideoRef.value !== element) return
          if (pendingAuditionMediaId != null && pendingAuditionMediaId === stageCurrentMediaId.value) {
            pendingAuditionMediaId = null
            startStageAudition()
          }
        }
        element.addEventListener('loadedmetadata', onLoadedMetadata)
        clearStageNativeListeners = () => element.removeEventListener('loadedmetadata', onLoadedMetadata)
        element.src = getMediaFileUrl(fileHash)
        element.loop = true
        syncStageVideoPlayback()
      },
    })
    stageMsePlayback = playback
    void playback.start().catch(() => {}).finally(() => {
      // Foreground state may change while the async pipeline is preparing.
      if (stageMsePlayback === playback) syncStageVideoPlayback()
    })
  }, { immediate: true, flush: 'post' })

  // The hero is ambient media. Pause it whenever its view, layout, overlay, or
  // app window stops being the user's foreground surface.
  watch(
    [stageViewActive, stageWindowFocused, layoutMode, () => slideshowState.active, () => compareState.active],
    syncStageVideoPlayback,
  )

  window.addEventListener('focus', updateStageWindowFocus)
  window.addEventListener('blur', updateStageWindowFocus)
  document.addEventListener('visibilitychange', updateStageWindowFocus)
})
onUnmounted(() => {
  stopStageAudition()
  destroyStageMsePlayback()
  window.removeEventListener('focus', updateStageWindowFocus)
  window.removeEventListener('blur', updateStageWindowFocus)
  document.removeEventListener('visibilitychange', updateStageWindowFocus)
})

const stageContextMenu = useMediaContextMenu()
function handleStageContextMenu(event: MouseEvent) {
  if (stageCurrentMediaId.value == null) return
  stageContextMenu.show({
    event,
    mediaId: stageCurrentMediaId.value,
    assetId: stageCurrentJob.value?.result_asset_id,
    fileHash: stageCurrentHash.value ?? undefined,
  })
}
const stageGenerationTime = computed<number | null>(() => {
  if (stageCurrentMediaId.value == null) return null
  const time = jobsManager?.mediaGenerationTimes.value?.[stageCurrentMediaId.value]
  return time ? Math.round(time * 10) / 10 : null
})
const stageAutoDeleteTime = computed<string | null>(() => {
  const expiresAt = stageCurrentJob.value?.expires_at
  if (!expiresAt) return null
  return formatRemainingTime(expiresAt)
})
const stageVideoLength = computed<string>(() => {
  // Only video and audio carry a length; it follows the result, not the tool.
  if (stageCurrentMediaId.value == null) return ''
  return formatClipLength(jobsManager?.mediaDurations.value?.[stageCurrentMediaId.value])
})
const stageOnNewest = computed(() => {
  const list = stageCompletedJobs.value
  return !!stageCurrentJob.value && list.length > 0 && stageCurrentJob.value.id === list[0].id
})
const stageMarkers = computed(() => jobsManager?.availableMarkers.value || [])

// Artwork bounds. The hero column measures itself and the result's natural
// size; the frame and its action band are then sized to the contained picture
// so the controls hug it. Unknown size (audio, not loaded yet) keeps the
// full-column layout.
// Band height: the 32px action row plus its 8px gap; 44px targets on touch.
// The phone's band hugs the picture: 44px targets and a 4px gap.
const heroBarH = computed(() => (isCompact.value ? 48 : isCoarsePointer.value ? 52 : 44))
// The one media-action treatment of a result band (the slideshow's rail and the
// chat's preview use it too): a bare target at rest, a backing only when set.
const RESULT_ACTION = 'inline-flex h-9 w-9 flex-none items-center justify-center rounded-md text-content-tertiary transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:h-11 coarse:w-11'
const HERO_BAR_MIN_W = 232
// The band's bare 36/44px targets reach past the artwork by their own padding,
// so the glyphs, not the invisible targets, line up with the picture's edges.
const heroBarBleed = computed(() => {
  const art = heroArt.value
  const col = heroColSize.value
  if (!art || !col) return 0
  const inset = isCompact.value || isCoarsePointer.value ? 14 : 10
  return art.barW + 2 * inset <= col.w ? inset : 0
})
const heroColRef = ref<HTMLElement | null>(null)
const heroColSize = ref<{ w: number, h: number } | null>(null)
const heroNatural = ref<{ w: number, h: number } | null>(null)
const heroArt = computed(() => {
  const col = heroColSize.value
  const nat = heroNatural.value
  if (!col || !nat || outputsAudio.value || stageCurrentMediaId.value == null) return null
  const availH = col.h - heroBarH.value
  if (col.w <= 0 || availH <= 0) return null
  const scale = Math.min(col.w / nat.w, availH / nat.h)
  const w = Math.max(1, Math.floor(nat.w * scale))
  const h = Math.max(1, Math.floor(nat.h * scale))
  return { w, h, barW: Math.min(col.w, Math.max(w, HERO_BAR_MIN_W)) }
})
function onHeroMediaMeasure(e: Event) {
  const t = e.target
  let w = 0
  let h = 0
  if (t instanceof HTMLImageElement) { w = t.naturalWidth; h = t.naturalHeight }
  else if (t instanceof HTMLVideoElement) { w = t.videoWidth; h = t.videoHeight }
  if (w > 0 && h > 0) heroNatural.value = { w, h }
}
// The hero box is measured, not the column: the column is sized to the artwork
// and sits at the top, like the form beside it.
const heroBoxRef = ref<HTMLElement | null>(null)
const railBoxEl = ref<HTMLElement | null>(null)
// Roomy with a picture on screen: the hero, its action band and the strip stack
// from the top as one media unit.
const roomyStacked = computed(() => roomyTool.value && !!heroArt.value)
let heroColObserver: ResizeObserver | null = null
function measureHeroBox(el: HTMLElement) {
  const cs = getComputedStyle(el)
  const px = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight)
  const py = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom)
  // Roomy stacks the hero, its band and the strip as one unit from the top, so
  // the hero's own height depends on its content: its room is the row minus the
  // strip instead.
  const row = columnsRowEl.value
  const rail = railBoxEl.value
  const h = roomyTool.value && row && rail ? row.clientHeight - rail.offsetHeight : el.clientHeight
  heroColSize.value = { w: Math.max(0, el.clientWidth - px), h: Math.max(0, h - py) }
}
watch(heroBoxRef, (el) => {
  heroColObserver?.disconnect()
  heroColObserver = null
  if (!el) { heroColSize.value = null; return }
  heroColObserver = new ResizeObserver(() => measureHeroBox(el))
  heroColObserver.observe(el)
  if (columnsRowEl.value) heroColObserver.observe(columnsRowEl.value)
  measureHeroBox(el)
})
watch(roomyTool, () => { if (heroBoxRef.value) nextTick(() => measureHeroBox(heroBoxRef.value!)) })
// Images served from cache may finish before the capture listener exists.
watch(heroColRef, (el) => {
  if (!el) return
  nextTick(() => {
    const m = el.querySelector('img, video') as HTMLImageElement | HTMLVideoElement | null
    if (m) onHeroMediaMeasure({ target: m } as unknown as Event)
  })
})
onBeforeUnmount(() => { heroColObserver?.disconnect() })
function stageHasMarker(markerId: number): boolean {
  if (stageCurrentMediaId.value == null) return false
  const ms: any[] = jobsManager?.mediaMarkers.value?.[stageCurrentMediaId.value] || []
  return ms.some((m: any) => m.id === markerId)
}

// Clicking a thumbnail in the stage strip pins a completed job onto the hero.
// Clicking the already-focused thumbnail again opens it in the slideshow, which
// keeps the second click useful and matches Studio's thumbnail muscle memory.
// Other statuses (e.g. failed) fall through to the normal click handler.
function stagePinJob(job: any) {
  if (job?.status === 'completed' && job.result_media_id) {
    if (job.result_media_id === stageCurrentMediaId.value && !stageLiveShowing.value) {
      handleJobClick(job)
    } else {
      clearStageLive()
      requestStageAudition(job.result_media_id)
      stagePinnedMediaId.value = job.result_media_id
    }
  } else {
    handleJobClick(job)
  }
}

// Clicking a live tile in the strip puts that job's preview on the hero.
function handleLiveClick(job: any) {
  if (layoutMode.value !== 'stage') return
  stageLiveJobId.value = job.id
}

// The queue rail is a single control across both modes — route clicks based on
// the active mode. Stage pins to the hero; Studio opens the slideshow.
function handleQueueClick(job: any) {
  if (layoutMode.value === 'stage') {
    stagePinJob(job)
  } else {
    handleJobClick(job)
  }
}

// Hero-capable live entries, matching the strip's tile order: they sit above
// the completed list, so arrow keys traverse live tiles → completed jobs as
// one continuous list.
const stageLiveNavJobs = computed<any[]>(() =>
  (jobsManager?.jobs.value || []).filter(
    (j: any) => j.status === 'processing' && jobsManager?.jobProgress.value?.[j.id]?.previewUrl
  )
)

// ←/→ navigate the hero through live entries then completed jobs (newest at
// index 0 of each group). Right = older.
function stageNav(delta: number) {
  const live = stageLiveNavJobs.value
  const list = stageCompletedJobs.value
  const total = live.length + list.length
  if (!total) return

  let idx: number
  const liveIdx = stageLiveJobId.value != null
    ? live.findIndex((j: any) => j.id === stageLiveJobId.value)
    : -1
  // Only navigate from the live entry when it's actually on the hero. A job
  // can be selected-but-not-showing (previews off, a cloud tool, or before
  // its first frame); treating that as the live position would discard where
  // the user actually is and jump them to the newest completed result.
  if (liveIdx >= 0 && stageLiveShowing.value) {
    idx = liveIdx
  } else {
    const curId = stageCurrentJob.value?.id
    let cIdx = list.findIndex((j: any) => j.id === curId)
    if (cIdx < 0) cIdx = 0
    idx = live.length + cIdx
  }

  const next = Math.max(0, Math.min(total - 1, idx + delta))
  if (next === idx) return
  if (next < live.length) {
    stageLiveJobId.value = live[next].id
  } else {
    clearStageLive()
    const target = list[next - live.length]
    requestStageAudition(target.result_media_id)
    // Landing on the newest completed = follow (pin null), matching
    // jump-to-newest semantics so later arrivals keep advancing the hero.
    stagePinnedMediaId.value = next - live.length === 0 ? null : target.result_media_id
  }
}

// Touch: swipe the hero left/right to page through results, the same gesture
// (and thresholds) as the slideshow; data-no-drawer-swipe keeps the app's
// swipe-to-open navigation drawer off it. Left = older, matching → and the strip.
// The picture follows the finger, then snaps back as the next one lands.
const heroDragX = ref(0)
const heroDragSettling = ref(false)
const heroSwipeStyle = computed(() => (heroDragX.value || heroDragSettling.value)
  ? { transform: `translateX(${heroDragX.value}px)`, transition: heroDragSettling.value ? 'transform 180ms ease-out' : 'none' }
  : undefined)
let heroSettleTimer: ReturnType<typeof setTimeout> | null = null
const heroSwipe = createSlideshowSwipe({
  // The left edge still opens the navigation drawer, as over the slideshow.
  reserveGesture: (event: TouchEvent) => isCompact.value && isDrawerEdgeTouch(event),
  // Not gated on layoutMode: phones show the hero in Studio too, and a
  // refused gesture would also swallow the tap that opens the slideshow.
  canNavigate: () => !slideshowState.active,
  navigate: (direction: string) => {
    if (direction === 'next') stageNav(1)
    else if (direction === 'previous') stageNav(-1)
  },
  // Damped so the picture reads as draggable without leaving the hero.
  drag: (dx: number) => { heroDragSettling.value = false; heroDragX.value = dx * 0.35 },
  release: () => {
    if (!heroDragX.value) return
    heroDragSettling.value = true
    heroDragX.value = 0
    if (heroSettleTimer) clearTimeout(heroSettleTimer)
    heroSettleTimer = setTimeout(() => { heroDragSettling.value = false }, 200)
  },
})
onBeforeUnmount(() => { if (heroSettleTimer) clearTimeout(heroSettleTimer) })

// "Jump to newest" is a deliberate staging too — it earns the audible pass.
function stageJumpToNewest() {
  clearStageLive()
  requestStageAudition(stageCompletedJobs.value[0]?.result_media_id)
  stagePinnedMediaId.value = null
}
function stageKeydown(e: KeyboardEvent) {
  // Tool views are KeepAlive'd, so this window listener stays bound while the
  // view is backgrounded (deactivation never reaches onUnmounted). Without the
  // stageViewActive gate, arrowing through results in ONE tool navigates the
  // hero of every other cached stage-mode tool — and preventDefault steals the
  // key from the view actually on screen.
  if (!stageViewActive.value || layoutMode.value !== 'stage' || slideshowState.active) return
  const ae = document.activeElement as HTMLElement | null
  if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable || ae.closest?.('.cm-editor'))) return
  if (e.key === 'ArrowRight' || e.key === 'd') { e.preventDefault(); stageNav(1) }
  else if (e.key === 'ArrowLeft' || e.key === 'a') { e.preventDefault(); stageNav(-1) }
  else if (e.key === 'Home') { e.preventDefault(); stageNav(-Infinity) }
  else if (e.key === 'End') { e.preventDefault(); stageNav(Infinity) }
  // Slideshow muscle memory: m auditions the staged clip (one audible pass).
  else if (e.key === 'm' && outputsVideo.value && stageHasAudio.value) { e.preventDefault(); toggleStageAudition() }
}
onMounted(() => window.addEventListener('keydown', stageKeydown))
onUnmounted(() => window.removeEventListener('keydown', stageKeydown))

const { enterSlideshowMode, exitSlideshowMode, slideshowActive } = useTabNavigation()
const { getProvider, getProviderTool, getToolState, saveToolState, refreshProviderTools, subscribeToProviderChanges, uploadToTool, fetchProvidersAndTools } = useProvidersApi()

// WebSocket subscription for provider status changes
let unsubscribeFromProviderChanges: (() => void) | null = null
let foreverModeUnsubscribers: Array<() => void> = []
const { getMediaItem, getMediaFileUrl, getThumbnailUrl, getMseLoopUrls, getProject } = useMediaApi()
const { removeAssets } = useAssetTrash()
const trashAsset = (assetId: number, permanent = false) => removeAssets([assetId], permanent)
// Alt (Option on macOS) over the stage trash button: Delete permanently.
const { armed: stageTrashArmed, hoverHandlers: stageTrashHoverHandlers } = usePermanentDeleteHover()
const { formatRemainingTime } = useExpirationClock()
const { compareState, enterCompare, exitCompare, swapImages: swapCompareImages } = useCompare()

// Tool data - now a provider tool with state
interface ToolWithState extends ProviderTool {
  state: Record<string, any>
  generator: string  // Alias for metadata.generator_name
  model: string      // Alias for metadata.model_name
}
const tool = ref<ToolWithState | null>(null)
const isInitialLoading = ref(true)
const error = ref<{ message: string; statusCode?: number } | null>(null)
const submissionError = ref<string | null>(null)
// Discriminator for the last submission error, e.g. 'llm_insufficient_balance'
// (enhance-at-submit has no LLM entitlement) — drives the CTA shown beside
// the error text; never folded into the error string itself.
const submissionErrorCode = ref<string | null>(null)

// No LLM configured at all = the user opted out of LLM features: the agent
// dock hides; an enabled enhancement still requires a working model. A configured-but-broken LLM changes
// nothing here — submits keep failing loudly with the CTA below.
const { llmUnconfigured, checkAgentModels } = useAgentModelAvailability()
void checkAgentModels()

function openChatModelSettings() {
  window.dispatchEvent(new CustomEvent('open-settings', { detail: 'ai-services' }))
}

function classifySubmissionError(err: any): string {
  const detail = err?.response?.data?.detail
  // A chat model the run needed is gone (removed elsewhere): re-read what's set up, so
  // the prompt menu says so and the next run goes without one.
  if (err?.response?.status === 424) void checkAgentModels(null, true)
  const code = typeof detail === 'object' ? detail?.code : null
  submissionErrorCode.value = code || null
  // A program run that had to read its prompt itself and couldn't: the same plain words
  // as the editor's prepare (the server's own wording is for the agent and logs). The
  // per-image enhancer's errors keep their own messages.
  if (promptProgram.status.value !== 'off' && isPrepareFailureCode(code)) return fallbackNotice(code, PROMPT_BRAND).head
  if (typeof detail === 'string') return detail
  return detail?.message || 'Failed to submit job'
}

const submissionCloudConnecting = ref(false)
async function openCloudAccountUrl(url: string) {
  if (isDesktop()) {
    const { desktop } = await import('../desktop')
    await desktop.openExternal(url)
  } else {
    window.open(url, '_blank')
  }
}

async function connectStimmaCloudForSubmission() {
  if (!isAuthenticated.value) {
    window.dispatchEvent(new CustomEvent('open-settings', { detail: 'ai-services' }))
    return
  }
  submissionCloudConnecting.value = true
  try {
    await ensureCloudBaseUrl()
    await openCloudAccountUrl(`${cloudBaseUrl.value}/link/addcredits`)
  } catch (err: any) {
    console.error('Failed to open Stimma account action:', err)
  } finally {
    submissionCloudConnecting.value = false
  }
}
let loadRetryTimeout: ReturnType<typeof setTimeout> | null = null
let availabilityPollInterval: ReturnType<typeof setInterval> | null = null
const LOAD_RETRY_DELAY_MS = 1000
// Provider status changes normally arrive over WebSocket. Keep HTTP polling as
// a low-frequency fallback in case an event is missed, rather than hitting the
// tool descriptor endpoint every second while a provider is offline.
const AVAILABILITY_POLL_MS = 30_000

// Flag to prevent loadPendingGeneration from re-running or being overwritten
const pendingGenerationApplied = ref(false)
// Loading state for async operations (e.g., LLM lora matching)
const loadingGenerationConfig = ref(false)

// Remix state - tracks which media item the current config was remixed from
const remixSource = ref<{
  mediaId: number
  promptSnippet: string
  renderedPrompt?: string  // expanded prompt (wildcards resolved)
  seed?: number | null      // seed from original generation for reproducibility
  // Enhance/translate settings the source image was generated with, so "Use
  // Prompt" can restore them (translate is only present for newer generations).
  promptMetadata?: PromptMetadata
} | null>(null)

// Debug: Copy tool JSON
async function copyToolJson() {
  if (!tool.value) return
  try {
    const response = await fetch(`/api/tools/provider-tool/${tool.value.full_tool_id}/raw-schema`)
    if (!response.ok) {
      throw new Error('Failed to fetch tool schema')
    }
    const data = await response.json()
    const jsonStr = JSON.stringify(data, null, 2)
    const success = await copyToClipboard(jsonStr)
    if (success) {
      addToast('Tool JSON copied to clipboard', 'success', 2000)
    }
  } catch (err) {
    console.error('Failed to copy tool JSON:', err)
    addToast('Failed to copy tool JSON', 'error', 3000)
  }
}

// Note: inline param editing now lives in SchemaParamGroup

// Tool availability computed properties
const toolAvailability = computed(() => tool.value?.availability || 'available')
const providerDisplayName = computed(() => tool.value?.provider_name || tool.value?.provider_id || 'Provider')
const toolDisplayName = computed(() => tool.value?.name || 'this tool')

// Upstream credit for tools built on third-party work (e.g. the Darkroom
// tools). Rendered as a link in the subtitle line; opens the system browser.
const toolAttribution = computed(() => {
  const a = (tool.value?.metadata as any)?.attribution
  return a && typeof a.label === 'string' && typeof a.url === 'string' ? a : null
})

async function openAttributionUrl() {
  if (!toolAttribution.value) return
  const url = toolAttribution.value.url
  if (isDesktop()) {
    try {
      const { desktop } = await import('../desktop')
      await desktop.openExternal(url)
      return
    } catch {
      // fall through to window.open
    }
  }
  window.open(url, '_blank', 'noopener,noreferrer')
}
const isStimmaCloudTool = computed(() => isStimmaCloud(tool.value))

// Tools that can spend money: Stimma's own, and saved tools (one can call a
// Stimma tool inside it). Matches PAID_PROVIDER_IDS in agent/v2/permissions.py.
const isPaidTool = computed(() => isStimmaCloudTool.value || tool.value?.provider_id === 'user-tools')

// Generate Forever's auto-stop guards against running up a bill, so it is on
// by default only for paid tools; local tools (ComfyUI, Draw Things) run free.
const FOREVER_PAID_IDLE_LIMIT = 50
const foreverIdleLimit = computed(() =>
  uiState.value.generateForeverIdleLimit ?? (isPaidTool.value ? FOREVER_PAID_IDLE_LIMIT : 0))

// Forever concurrency: local tools (ComfyUI, Draw Things) default to Auto so
// every GPU stays busy; paid tools default to 2 to keep spending in check.
const FOREVER_PAID_CONCURRENCY = 2
const foreverConcurrencySetting = computed(() =>
  uiState.value.generateForeverConcurrency
  ?? (isPaidTool.value ? FOREVER_PAID_CONCURRENCY : FOREVER_CONCURRENCY_AUTO))

function setForeverConcurrency(value: number) {
  uiState.value.generateForeverConcurrency = value
  uiState.value.generateForeverConcurrencyChosen = true
}

function setForeverIdleLimit(limit: number) {
  uiState.value.generateForeverIdleLimit = limit
  uiState.value.generateForeverIdleLimitChosen = true
}

// True when the selected tool is Ideogram 4 — gates the prompt editor's JSON
// mode (Ideogram 4 is trained on structured JSON captions). The Ideogram 4 tools
// register model_vendor 'ideogram' with model 'ideogram:4@0' / name 'Ideogram 4.0',
// or 'ideogram-v4.6' / 'Ideogram 4.6'. Mirrors is_ideogram4 in prompt_pipeline.py.
// An Ideogram 4.6 edit (input images) takes its instruction caption instead of the
// caption of the whole image: the server picks that from the inputs it receives.
const isIdeogram4 = computed(() => {
  const t = tool.value
  if (!t) return false
  const vendor = (t.model_vendor || (t.metadata as any)?.model_vendor || '').toLowerCase()
  if (vendor !== 'ideogram') return false
  const model = (t.model || (t.metadata as any)?.model_name || t.name || '').toLowerCase()
  return /ideogram[\s:_-]*v?4(\b|@|\.0|$)/.test(model) || model.includes('ideogram:4')
})

// The tool's model string — sent to the enhance endpoint, which classifies it
// server-side (model_family) to pick the enhancement style. Raw string stays local.
const toolModelString = computed<string>(() => {
  const t = tool.value
  if (!t) return ''
  return (t.model || (t.metadata as any)?.model_name || t.name || '') as string
})

// Enhance Prompt routing: Ideogram converts to structured JSON (post-resolve, so
// wildcards are expanded and the real canvas is known); every other model gets a
// text rewrite (pre-resolve) whose concrete style the backend picks by family.
const enhanceMode = computed<'text' | 'ideogram-json'>(() =>
  isIdeogram4.value ? 'ideogram-json' : 'text'
)

// ----- User (frozen-flow) tool editing -----
// A tool the user made by freezing a flow. These are editable in place here so
// the tool's own page is the obvious place to find "edit this tool".
const isUserTool = computed(
  () =>
    tool.value?.provider_id === 'user-tools' ||
    (tool.value?.metadata as any)?.provenance === 'user-flow',
)
const userToolId = computed<number | null>(() => {
  const id = (tool.value?.metadata as any)?.user_tool_id
  return id != null ? Number(id) : null
})

const { getFlow } = useFlowsApi()
const editToolDialogOpen = ref(false)
const editingToolRow = ref<any | null>(null)
const editingFlowOutputNames = ref<string[]>([])
const editingFlowName = ref<string | null>(null)

async function openEditUserTool() {
  const id = userToolId.value
  if (id == null) return
  try {
    const base = getApiBase()
    const resp = await axios.get(`${base}/user-tools/${id}`)
    const row = resp.data
    // Derive the backing flow's declared output names for the binding select.
    let outputNames: string[] = []
    editingFlowName.value = null
    if (row?.flow_id != null) {
      try {
        const flow: any = await getFlow(row.flow_id)
        editingFlowName.value = flow?.name || null
        const schema = flow?.output_schema
        if (schema && typeof schema === 'object') {
          const props = schema.properties && typeof schema.properties === 'object' ? schema.properties : schema
          outputNames = Object.keys(props).filter((k) => !['type', 'properties', 'required'].includes(k))
        }
      } catch (_) { /* non-fatal */ }
    }
    for (const v of Object.values(row?.output_map || {})) {
      if (v && !outputNames.includes(v as string)) outputNames.push(v as string)
    }
    editingFlowOutputNames.value = outputNames
    editingToolRow.value = row
    editToolDialogOpen.value = true
  } catch (err) {
    addToast('Could not load tool for editing', 'error', 5000)
  }
}

async function onUserToolEdited() {
  editToolDialogOpen.value = false
  editingToolRow.value = null
  try { await fetchProvidersAndTools(true) } catch (_) { /* best-effort */ }
}

function onUserToolDeleted() {
  editToolDialogOpen.value = false
  editingToolRow.value = null
  fetchProvidersAndTools(true).catch(() => {})
  // The tool no longer exists — leave its page.
  router.push({ name: 'all-tools' }).catch(() => {})
}

function onEditOpenBackingFlow(flowId: number | string) {
  editToolDialogOpen.value = false
  router.push({ name: 'flow', params: { id: String(flowId) } }).catch(() => {})
}

// Format task types for display (e.g., "text-to-image" -> "Text to Image")
const taskTypesDisplay = computed(() => {
  const taskTypes = tool.value?.task_types
  if (!taskTypes || taskTypes.length === 0) return null
  return taskTypes
    .map(t => formatTaskTypeLabel(t))
    .join(' · ')
})

// Resting meta shows the first task; the whole line, with every task and the
// output destination, is the tooltip.
const primaryTaskLabel = computed(() => {
  const taskTypes = tool.value?.task_types
  if (!taskTypes || taskTypes.length === 0) return null
  const first = formatTaskTypeLabel(taskTypes[0])
  return taskTypes.length > 1 ? `${first} +${taskTypes.length - 1}` : first
})

const headerMetaTitle = computed(() => {
  const parts = []
  if (instanceCustomName.value) parts.push(tool.value?.name)
  parts.push(isStimmaCloudTool.value ? STIMMA_TOOL_PROVIDER_DISPLAY_NAME : providerDisplayName.value)
  if (taskTypesDisplay.value) parts.push(taskTypesDisplay.value)
  parts.push(`Output: ${projectScopeId.value == null ? 'No project' : projectScopeName.value}`)
  return parts.filter(Boolean).join(' · ')
})

const unavailableTitle = computed(() => {
  return `${providerDisplayName.value} Is Unavailable`
})

const unavailableSubtitle = computed(() => {
  if (toolAvailability.value === 'disconnected' || toolAvailability.value === 'unconfigured') {
    return `You will not be able to use ${toolDisplayName.value} until it re-connects.`
  }
  return ''
})

// Note: SPECIAL_PARAM_NAMES, genericParams, groupedGenericParams moved to useToolSchemaFeatures

// Generator type detection - uses tool.metadata
const selectedGeneratorInfo = computed(() => {
  if (!tool.value?.metadata) return null
  return {
    type: tool.value.metadata.generator_type,
    name: tool.value.metadata.generator_name,
  }
})

const projectScopeName = ref('Untitled Project')

watch(projectScopeId, async (projectId) => {
  if (projectId == null) {
    projectScopeName.value = 'Untitled Project'
    return
  }

  try {
    const project = await getProject(projectId)
    projectScopeName.value = project?.name?.trim() || 'Untitled Project'
  } catch (err) {
    console.warn('Failed to load project scope name:', err)
    projectScopeName.value = 'Untitled Project'
  }
}, { immediate: true })

// Note: Schema-driven feature detection moved to useToolSchemaFeatures composable
// (hasWidthHeight, hasAspectRatio, hasMegapixels, hasPrompt, mediaInputConfig, etc.)

// Auto-select nearest aspect ratio when image is added
function aspectRatioToDecimal(ar: string): number {
  const [w, h] = ar.split(':').map(Number)
  return w / h
}

function findNearestAspectRatio(width: number, height: number): string {
  const choices = aspectRatioChoices.value
  if (choices.length === 0) return '1:1'

  const imageAspect = width / height
  let nearestAR = choices[0]
  let smallestDiff = Infinity

  for (const ar of choices) {
    const arDecimal = aspectRatioToDecimal(ar)
    const diff = Math.abs(imageAspect - arDecimal)
    if (diff < smallestDiff) {
      smallestDiff = diff
      nearestAR = ar
    }
  }

  return nearestAR
}

// Computed getter for media input items — keyed by which parameter_schema
// property (and matching globalPrefs array) this slot is, NOT by accept type:
// a video-only filter still uses the input_images slot/param, just narrowed
// to video via x-accept-media (see MediaInputConfig.paramKey).
const mediaInputItems = computed(() => {
  if (!mediaInputConfig.value) return []
  return mediaInputConfig.value.paramKey === 'input_images'
    ? globalPrefs.value.inputImages
    : globalPrefs.value.inputVideos
})

const additionalVisualMediaInputConfigs = computed(() =>
  visualMediaInputConfigs.value.slice(1)
)

function mediaItemsForConfig(config: MediaInputConfig): any[] {
  return config.paramKey === 'input_videos'
    ? globalPrefs.value.inputVideos
    : globalPrefs.value.inputImages
}

function updateMediaItemsForConfig(config: MediaInputConfig, items: any[]) {
  if (config.paramKey === 'input_videos') globalPrefs.value.inputVideos = items
  else globalPrefs.value.inputImages = items
}

const isReferenceToVideo = computed(() =>
  (tool.value?.task_types || [tool.value?.task_type]).includes('reference-to-video')
)

function slotLabelsForConfig(config: MediaInputConfig | null): string[] {
  if (!config || !isReferenceToVideo.value) return []
  if (config.paramKey === 'input_images') {
    return Array.from({ length: config.max }, (_, i) => `Picture ${i + 1}`)
  }
  return Array.from({ length: config.max }, (_, i) => `Audio ${i + 1} · Video ${i + 1}`)
}

const referenceAudioSlotLabels = computed(() => {
  if (!audioInputConfig.value || !isReferenceToVideo.value) return []
  const offset = globalPrefs.value.inputVideos.length
  return Array.from(
    { length: audioInputConfig.value.max },
    (_, i) => `Audio ${offset + i + 1}`,
  )
})

// Update handler for media input items
function updateMediaInputItems(items: any[]) {
  if (!mediaInputConfig.value) return
  if (mediaInputConfig.value.paramKey === 'input_images') {
    globalPrefs.value.inputImages = items
  } else {
    globalPrefs.value.inputVideos = items
  }
  // Leaving an empty batch slot drops back to ordinary single-input mode.
  if (globalPrefs.value.batchMode && items.length === 0) {
    globalPrefs.value.batchMode = false
  }
}

// Reference audio is its own input section (audio-conditioned tools); it has a
// dedicated picker and state slot, independent of the visual input above.
const audioInputItems = computed(() => {
  if (!audioInputConfig.value) return []
  return globalPrefs.value.inputAudios
})

function updateAudioInputItems(items: any[]) {
  if (!audioInputConfig.value) return
  globalPrefs.value.inputAudios = items
}

// Explode a batch into ordinary reference items: keep what the slot can hold,
// and apply the batch's image adjustments to each kept item. Items are only
// dropped if the batch is larger than the input can hold; that's the only case
// worth a warning.
async function explodeBatch() {
  const max = mediaInputConfig.value?.max ?? 1
  const items = mediaInputItems.value
  const n = items.length
  const dropped = Math.max(0, n - max)

  const message = dropped > 0
    ? `This batch has ${n} images but this input only holds ${max}. Exploding keeps the first ${max} as separate reference images and drops the other ${dropped}.`
    : `Turn this batch into ${n} separate reference image${n === 1 ? '' : 's'} with the same image adjustments.`
  const ok = await confirmModal({
    title: 'Explode batch',
    message,
    confirmText: 'Explode',
  })
  if (!ok) return

  // Carry the batch's uniform prep (set on the representative) onto every kept
  // item. The representative is already processed; the others get the prep
  // metadata and MediaPicker's watcher applies it to each.
  const rep: any = items[0] || {}
  const prepFields = {
    _scale: rep._scale ?? null,
    _flip: rep._flip ?? null,
    _crop: rep._crop ?? null,
    _preprocessor: rep._preprocessor ?? null,
    _preprocessorParams: rep._preprocessorParams ?? null,
    _extendPadding: rep._extendPadding ?? null,
    _extendBgColor: rep._extendBgColor ?? null,
  }
  const kept = items.slice(0, max).map((it: any, idx: number) =>
    idx === 0 ? it : { ...it, ...prepFields }
  )
  globalPrefs.value.batchMode = false
  updateMediaInputItems(kept)
}

// Lightweight promise-based confirm modal (no browser alert/confirm sheets).
const confirmModalState = ref<{ show: boolean; title: string; message: string; confirmText: string }>({
  show: false, title: '', message: '', confirmText: 'Confirm',
})
let confirmResolver: ((ok: boolean) => void) | null = null
function confirmModal(opts: { title: string; message: string; confirmText?: string }): Promise<boolean> {
  confirmModalState.value = {
    show: true, title: opts.title, message: opts.message, confirmText: opts.confirmText || 'Confirm',
  }
  return new Promise<boolean>((resolve) => { confirmResolver = resolve })
}
function resolveConfirm(ok: boolean) {
  confirmModalState.value = { ...confirmModalState.value, show: false }
  confirmResolver?.(ok)
  confirmResolver = null
}

// Video frame images for image-to-video (initialized after toolId is available).
// Typed as MediaItem so the slots can carry dimensions + prep metadata (scale,
// flip, extend, paint, preprocess) just like ordinary reference images.
const videoImages = reactive({
  startImage: null as MediaItem | null,
  endImage: null as MediaItem | null
})

// Bridge between the named-slot picker (an ordered MediaItem[] — index 0 = start,
// index 1 = end) and videoImages, which stays the source of truth for the i2v
// generation / remix / enhancer paths. frameItems compacts to non-empty slots so
// a lone image always reads as the start frame.
const frameItems = computed<MediaItem[]>(() => {
  const out: MediaItem[] = []
  if (videoImages.startImage) out.push(videoImages.startImage)
  if (videoImages.endImage) out.push(videoImages.endImage)
  return out
})

function updateFrameItems(items: MediaItem[]) {
  videoImages.startImage = items[0] ? { ...items[0] } : null
  videoImages.endImage = items[1] ? { ...items[1] } : null
}

// Inpaint mask data URL
const maskDataUrl = ref<string | null>(null)

// Ref for MaskEditor (driven by the prompt agent's mask_* tools)
const maskEditorRef = ref<InstanceType<typeof MaskEditor> | null>(null)

// Mask editor modal state
const maskEditorModalOpen = ref(false)

// Note: inpaint/outpaint settings are now stored directly in modelParams
// using snake_case keys from the schema (e.g., context_expand_factor, mask_blend_pixels)

// Note: hasVideoFrames, hasMask, hasLoras, hasScaleFactor, hasUpscaleResolution, showUpscalePicker, hasResolution, hasFrameCount, outputsVideo, isFromScratch
// are now provided by useToolSchemaFeatures composable

// Note: generic-param formatting/editing helpers now live in SchemaParamGroup

// Note: promptPlaceholder is now provided by useToolSchemaFeatures composable

// Video-specific computed properties
const frameCountConfig = computed(() => {
  const props = tool.value?.parameter_schema?.properties || {}
  const schema = props.frame_count
  if (schema) {
    return {
      min: schema.minimum ?? 1,
      max: schema.maximum ?? 161,
      default: schema.default ?? 81,
    }
  }
  return { min: 1, max: 161, default: 81 }
})

// durationConfig / hasFps / fpsOptions now come from useToolSchemaFeatures
// (shared with ChainStepSettings.vue) — see the destructure below.

const estimatedDuration = computed(() => {
  // If tool uses duration param directly, use it
  if (modelParams.value.duration) {
    return Number(modelParams.value.duration).toFixed(1)
  }
  // Fall back to frames/fps calculation for frame_count-based tools
  const fps = modelParams.value.fps || 16
  const frames = modelParams.value.frameCount || 81
  return (frames / fps).toFixed(1)
})

// Note: State management (buildToolState, applyToolState, saveStateToLocalStorage, etc.)
// is now provided by useToolState composable

// Data from API
const outputFolder = ref<string | null>(null)

// Get fullToolId from props - this is constant for this component instance
// (each tool gets its own KeepAlive'd component instance via unique key)
const fullToolIdFromProps = props.fullToolId || ''
// Create a storage-safe ID (replace colons with underscores)
// Include project scope for project-scoped tool instances, then the instance
// suffix — every tool tab is an instance with fully independent state.
const ownProjectScopeId = projectScopeId.value
const projectSuffix = ownProjectScopeId ? `__project_${ownProjectScopeId}` : ''
const instanceSuffix = instanceScopeId ? `__i_${instanceScopeId}` : ''
const toolIdForStorage = fullToolIdFromProps.replace(/:/g, '_') + projectSuffix + instanceSuffix
// Each tool tab owns two separate server-side scoped chats under this key:
// `tool_screen` (the user-facing prompt-assistant chat) and `fluent` (the
// headless Fluent + generation pipeline session).
const promptAgentScopeKey = toolIdForStorage.slice(-200)
const promptAgentProfileId = getCurrentProfileId()

// True when the CURRENT route addresses this exact component (tool + project
// + instance). KeepAlive keeps deactivated ToolViews' watchers live, and two
// instances of the same tool must not both consume a query-param handoff.
function isMyToolRoute(): boolean {
  if (route.name !== 'tool' || route.params.fullToolId !== fullToolIdFromProps) return false
  const rawProj = route.query.project_id
  const routeProj = rawProj == null ? null : parseInt(String(Array.isArray(rawProj) ? rawProj[0] : rawProj), 10) || null
  if ((ownProjectScopeId ?? null) !== routeProj) return false
  const rawInst = route.query.instance
  const routeInst = rawInst == null ? null : String(Array.isArray(rawInst) ? rawInst[0] : rawInst)
  return routeInst === instanceScopeId
}

function buildToolWithState(providerTool: ProviderTool, state: Record<string, any> = {}): ToolWithState {
  const derivedGenerator = providerTool.metadata?.generator_name ||
    (providerTool.provider_id.startsWith('builtin:')
      ? providerTool.provider_id.split(':')[1]
      : providerTool.provider_id)

  return {
    ...providerTool,
    state,
    generator: derivedGenerator,
    model: providerTool.metadata?.model_name || providerTool.name,
  }
}

function scheduleLoadRetry() {
  if (loadRetryTimeout) return
  loadRetryTimeout = setTimeout(async () => {
    loadRetryTimeout = null
    // Silent: keep the error state on screen while we reconnect in the
    // background instead of flickering the full-screen spinner each cycle.
    await loadTool(true, true)
  }, LOAD_RETRY_DELAY_MS)
}

function stopAvailabilityPolling() {
  if (availabilityPollInterval) {
    clearInterval(availabilityPollInterval)
    availabilityPollInterval = null
  }
}

function startAvailabilityPolling() {
  if (availabilityPollInterval || !tool.value) return
  availabilityPollInterval = setInterval(async () => {
    if (!tool.value || tool.value.availability === 'available') {
      stopAvailabilityPolling()
      return
    }
    try {
      const refreshedTool = await getProviderTool(tool.value.full_tool_id, { fresh: true })
      tool.value = buildToolWithState(refreshedTool, tool.value.state || {})
      if (refreshedTool.availability === 'available') {
        stopAvailabilityPolling()
      }
    } catch {
      // Keep polling until provider reconnects
    }
  }, AVAILABILITY_POLL_MS)
}

// Browser GUID to ensure unique generator instance IDs
// Store in localStorage so job history persists across browser restarts
const browserGuidKey = makeGlobalKey('browser_guid')
let tabGuid = localStorage.getItem(browserGuidKey)
if (!tabGuid) {
  // crypto.randomUUID is secure-context-only; fall back for plain-http
  // origins (e.g. dev server viewed through a LAN/proxy hostname).
  tabGuid = globalThis.crypto?.randomUUID?.() ?? `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`
  localStorage.setItem(browserGuidKey, tabGuid)
}

// Generator instance ID for this tool (unique per tool instance AND browser).
// Use @@ as separator to avoid ambiguity with hyphens in tool IDs (e.g., nano-banana vs nano-banana-edit).
// Tabs migrated from the pre-instance format carry a legacy (unsuffixed)
// feedScope so their job-feed history stays attached — prefer it when present.
const _tabsForFeed = useWorkspaceTabs()
const _feedTab = instanceScopeId ? _tabsForFeed.getToolInstanceTab(fullToolIdFromProps, projectScopeId.value, instanceScopeId) : undefined
const feedScope = _feedTab?.feedScope || toolIdForStorage
const generatorInstanceId = `tool-${feedScope}@@${tabGuid}`

// This instance's workspace tab (reactive — carries customName for the
// header title, updated by renames from here or the sidebar).
const ownTab = computed(() => instanceScopeId
  ? _tabsForFeed.getToolInstanceTab(fullToolIdFromProps, ownProjectScopeId, instanceScopeId)
  : undefined)
const instanceCustomName = computed(() => ownTab.value?.customName || null)

function renameInstance(name: string | null) {
  if (ownTab.value) _tabsForFeed.updateTabCustomName(ownTab.value.id, name)
}

// Scoped tool ID for localStorage keys (project suffix + instance suffix)
function scopedToolId(fullToolId: string): string {
  return fullToolId + projectSuffix + instanceSuffix
}

// Load saved video images for this tool (persistence for image-to-video)
function getVideoImagesKey(fullToolId: string) {
  return makeToolDbKey(scopedToolId(fullToolId), 'video_images')
}

// A legacy restored frame may be missing dimensions. MediaPicker repairs those
// asynchronously after mount; remember that identity so the repair is not
// mistaken for a newly selected frame and allowed to overwrite saved canvas
// dimensions during hydration.
let restoredStartAwaitingDimensions: { mediaId?: number; path?: string } | null = null

function loadVideoImages() {
  if (!tool.value) return
  const savedVideoImages = syncedStorage.getItem(getVideoImagesKey(tool.value.full_tool_id))
  if (savedVideoImages) {
    try {
      const parsed = JSON.parse(savedVideoImages)
      // Slots are ordered (start first). An end frame with no start — possible
      // under the old independent-slots picker — collapses up to the start slot.
      videoImages.startImage = parsed.startImage || parsed.endImage || null
      videoImages.endImage = parsed.startImage ? (parsed.endImage || null) : null
      restoredStartAwaitingDimensions = videoImages.startImage && (!videoImages.startImage.width || !videoImages.startImage.height)
        ? { mediaId: videoImages.startImage.mediaId, path: videoImages.startImage.path }
        : null
    } catch (e) {
      console.error('Failed to parse saved video images:', e)
    }
  } else {
    // Clear when switching to a tool with no saved video images
    videoImages.startImage = null
    videoImages.endImage = null
    restoredStartAwaitingDimensions = null
  }
}

// Save video images when they change
watch(videoImages, (newImages) => {
  if (tool.value) {
    syncedStorage.setItem(getVideoImagesKey(tool.value.full_tool_id), JSON.stringify(newImages))
  }
}, { deep: true })

// Persist remix source per-tool
function getRemixKey(fullToolId: string) {
  return makeToolDbKey(scopedToolId(fullToolId), 'remix')
}

function loadRemixState() {
  if (!tool.value) return
  const saved = syncedStorage.getItem(getRemixKey(tool.value.full_tool_id))
  if (saved) {
    try {
      remixSource.value = JSON.parse(saved)
    } catch (e) {
      console.error('Failed to parse saved remix source:', e)
      remixSource.value = null
    }
  } else {
    remixSource.value = null
  }
}

watch(remixSource, (newVal) => {
  if (tool.value) {
    if (newVal) {
      syncedStorage.setItem(getRemixKey(tool.value.full_tool_id), JSON.stringify(newVal))
    } else {
      syncedStorage.removeItem(getRemixKey(tool.value.full_tool_id))
    }
  }
})

// Auto-deactivate remix when the user makes a major prompt change.
// Gradual drift is fine — we only fire when the prompt shifts drastically in one go
// (e.g. clearing it, pasting something entirely new, or replacing 80%+ at once).
const remixPromptBaseline = ref<string | null>(null)
const REMIX_DEACTIVATE_THRESHOLD = 0.75  // 75% word-set difference triggers deactivation
const dismissedRemix = ref<{ mediaId: number; promptSnippet: string; renderedPrompt?: string; seed?: number | null; promptMetadata?: PromptMetadata } | null>(null)
let remixDeactivateSuppressedUntil = 0  // timestamp — detection suppressed until this time

// When remix is set, snapshot the current prompt as the baseline.
// When remix is cleared, drop the baseline.
watch(remixSource, (src) => {
  if (src) {
    remixPromptBaseline.value = globalPrefs.value.prompt
    dismissedRemix.value = null  // Clear any dismissed interstitial when a real remix is active
  } else {
    remixPromptBaseline.value = null
  }
})

// Suppress deactivation detection and re-baseline (used after remix-initiated prompt changes)
function suppressRemixDeactivation(durationMs = 30000) {
  remixDeactivateSuppressedUntil = Date.now() + durationMs
  // Also re-baseline so the new prompt is the reference point going forward
  remixPromptBaseline.value = globalPrefs.value.prompt
}

function calculateWordSetDifference(a: string, b: string): number {
  if (!a && !b) return 0
  if (!a || !b) return 1
  const words = (s: string) => new Set(s.toLowerCase().split(/\s+/).filter(w => w.length > 2))
  const setA = words(a)
  const setB = words(b)
  if (setA.size === 0 && setB.size === 0) return 0
  if (setA.size === 0 || setB.size === 0) return 1
  const intersection = [...setA].filter(w => setB.has(w)).length
  const union = new Set([...setA, ...setB]).size
  return union > 0 ? 1 - (intersection / union) : 1
}

let remixDeactivateTimer: ReturnType<typeof setTimeout> | null = null

// Caps the displayed "active" job count to generate-forever's concurrency
// (set up below, once uiState exists) - passed as a ref since uiState isn't
// defined yet at this point in setup. Null/unset (manual generation, forever
// mode off) leaves the active list uncapped.
const activeJobsCap = ref<number | null>(null)

// Job management composable - called at top level
// This MUST be called synchronously during setup, not in an async function
// taskType will be null initially, but jobs are filtered by generatorInstanceId anyway
const jobsManager = useGenerationJobs({
  taskType: null,  // We filter by generatorInstanceId instead
  generatorInstanceId: generatorInstanceId,
  // On a server with a shared workspace the tab's feed spans clients: a job
  // started on another one shows here too.
  feedScope: isServerMode() ? feedScope : null,
  activeCap: activeJobsCap
})
const { beginInstanceWork, setInstanceForeverMode, isInstanceActive } = useGenerationStatus()
// Preview images are sent only while this tool is on screen (KeepAlive
// active). The job feed itself stays followed while the view is cached.
useRealtimeTopic(() => isServerMode() ? `previews-feed:${feedScope}` : `previews:${generatorInstanceId}`)

// Generation preferences composable - called at TOP LEVEL during setup
// taskType is a placeholder - the real key is toolId which creates tool-specific storage
// We use 'text-to-image' as default taskType just to get proper defaults structure
const {
  globalPrefs,
  modelParams,
  uiState,
  preferencesLoaded,
  onGeneratorChanged,
  onModelChanged,
  saveModelParams,
  loadUIState,
  flushPendingSaves: flushGenerationPreferenceSaves,
} = useGenerationPreferences({
  taskType: 'text-to-image',  // Just for defaults structure - we manage our own state persistence
  // Instance-scoped: prompt/inputs (_global) and layout/batch (_ui) belong to
  // this tab, not the tool. (Pre-instance these leaked across project scopes.)
  fullToolId: scopedToolId(fullToolIdFromProps)
})

// Forever mode's "Auto" concurrency follows the tool provider's own limit
// instead of a saved number.
const providerMaxConcurrent = ref<number | null>(null)
async function refreshProviderMaxConcurrent() {
  const providerId = tool.value?.provider_id
  if (!providerId) return
  try {
    const provider = await getProvider(providerId)
    if (tool.value?.provider_id !== providerId) return
    providerMaxConcurrent.value = provider.max_concurrent > 0 ? provider.max_concurrent : null
  } catch (err) {
    console.warn('Could not read provider concurrency:', err)
  }
}
watch(() => tool.value?.provider_id, (id) => {
  providerMaxConcurrent.value = null
  if (id) void refreshProviderMaxConcurrent()
}, { immediate: true })
function resolveForeverConcurrency(setting: number | null | undefined): number {
  if (setting === FOREVER_CONCURRENCY_AUTO) return providerMaxConcurrent.value ?? 2
  return setting ?? 1
}
// The cap a running forever session registered with; the grid, warm pool and
// re-registrations keep it even if the provider's limit arrives or changes later.
const foreverRunConcurrency = ref<number | null>(null)
const foreverConcurrency = computed(() =>
  (uiState.value.generateForeverMode ? foreverRunConcurrency.value : null)
  ?? resolveForeverConcurrency(foreverConcurrencySetting.value))

watch(
  () => uiState.value.generateForeverMode ? foreverConcurrency.value : null,
  (cap) => { activeJobsCap.value = cap ?? null },
  { immediate: true }
)

// Layout-settled gate for the two "Make something wonderful" placeholders
// (stage hero + studio queue rail): a mode's placeholder disappears the
// instant a toggle starts (no leave transition) and only mounts — with a
// fade-in — once the width tween has settled in the new mode. Mid-tween the
// text would reflow inside the moving column. 320ms slightly trails the
// layout's duration-300. Lives below uiState's destructure because the
// immediate run reads layoutMode → uiState.
const layoutSettled = ref<'studio' | 'stage' | null>(null)
const stageHeroSettled = computed(() => layoutSettled.value === 'stage')
const studioRailSettled = computed(() => layoutSettled.value === 'studio')
let layoutSettleTimer: ReturnType<typeof setTimeout> | null = null
watch(layoutMode, (mode) => {
  if (layoutSettleTimer) clearTimeout(layoutSettleTimer)
  layoutSettled.value = null
  layoutSettleTimer = setTimeout(() => { layoutSettled.value = mode }, 320)
}, { immediate: true })

// Mirror armed forever mode into the shared generation-status registry: the
// sidebar spinner must run the entire time forever mode is on, including the
// gaps where no job is queued (waiting for a slot, idle). Cleared on unmount
// so a closed tab doesn't pin the spinner.
watch(
  () => uiState.value.generateForeverMode ?? false,
  (armed) => { setInstanceForeverMode(generatorInstanceId, armed) },
  { immediate: true }
)

// Running jobs or armed forever mode keep the phone's screen on: the user is
// watching results arrive, and the phone locking mid-run reads as the app
// stopping. The instance id is this device's own, so jobs another device
// started do not count.
const updateGeneratingKeepAwake = createMobileKeepAwakeLease()
watch(
  () => isInstanceActive(generatorInstanceId),
  (active) => { void updateGeneratingKeepAwake(active) },
  { immediate: true }
)

// --- Video dropped into an image slot → grab a still (centralized safety net) ---
// MediaPicker converts videos it accepts directly, but a video can reach an
// image-intent slot from other paths too: Send-to-Tool, restore/remix, and (in the
// Tauri app) native OS drags that bypass MediaPicker's browser handlers. This watcher
// (placed after globalPrefs is defined — its getter runs synchronously) normalizes
// ANY video that lands in an image-intent slot into a captured frame, so an
// image-only tool only ever receives an image. Skipped when the input_images slot is
// actually video-only (accept === 'video', e.g. the reverse filter) — see
// inputImagesSlotWantsStills — since that tool wants the whole video, not a frame.
// Role-aware default: generic inputs use the first frame; the i2v Start frame uses
// the source's LAST frame (extend forward) and the End frame its FIRST (connect
// into). If a frame can't be grabbed (e.g. an undecodable format), the entry is
// dropped with a message rather than left to crash the tool at run time.
const { extractFrame } = useVideoFrameExtraction()
const VIDEO_INPUT_EXTENSIONS = ['mp4', 'mov', 'avi', 'mkv', 'webm', 'm4v']

function isVideoInputEntry(entry: any): boolean {
  if (!entry || entry._videoSource) return false  // null, or already a grabbed still
  const name = String(entry.filename || entry.path || '').toLowerCase()
  const ext = name.split('.').pop()
  return !!ext && VIDEO_INPUT_EXTENSIONS.includes(ext)
}

async function grabFrameForEntry(entry: any, position: FramePosition): Promise<MediaItem> {
  // Server-side extract from the entry's video path (library original or reference
  // copy). The backend validates the path against allowed media dirs.
  if (!entry.path) throw new Error('No source available for this video.')
  const ext = await extractFrame({ sourcePath: entry.path, position })
  return {
    path: ext.path,
    filename: ext.filename,
    width: ext.width,
    height: ext.height,
    _videoSource: {
      mediaId: entry.mediaId,
      hash: entry.hash,
      filename: entry.filename || 'video',
      duration: ext.duration,
      fps: ext.fps,
      sourcePath: entry.path,
    },
    _frameTime: ext.time,
    _framePosition: position,
  }
}

// A video-only input_images slot (e.g. the reverse filter, x-accept-media:
// ['video']) stores its item in globalPrefs.inputImages too — paramKey and
// accept diverge there (see MediaInputConfig.paramKey) — so this safety net
// must not grab a frame for it; the tool wants the whole video.
function inputImagesSlotWantsStills(): boolean {
  return mediaInputConfig.value?.accept !== 'video'
}

function hasPendingVideoInput(): boolean {
  const imgs = (globalPrefs.value.inputImages || []) as MediaItem[]
  return (inputImagesSlotWantsStills() && imgs.some(isVideoInputEntry))
    || isVideoInputEntry(videoImages.startImage)
    || isVideoInputEntry(videoImages.endImage)
}

// In-flight guard doubles as a handle the submit path can await, so a fast Run
// can't beat the grab and ship a raw video.
let videoNormalizeInFlight: Promise<void> | null = null
function normalizeVideoInputsToFrames(): Promise<void> {
  if (videoNormalizeInFlight) return videoNormalizeInFlight
  if (!hasPendingVideoInput()) return Promise.resolve()

  const run = async () => {
    const imgs = (globalPrefs.value.inputImages || []) as MediaItem[]
    if (inputImagesSlotWantsStills() && imgs.some(isVideoInputEntry)) {
      // Rebuild the array, replacing videos with grabbed stills and dropping any we
      // can't read (so we never leave a video in an image slot, and never re-loop).
      const next: MediaItem[] = []
      for (const entry of imgs) {
        if (!isVideoInputEntry(entry)) { next.push(entry); continue }
        try {
          next.push(await grabFrameForEntry(entry, 'first'))
        } catch (e: any) {
          console.error('Frame grab failed:', e)
          addToast(e?.response?.data?.detail || e?.message || "Couldn't grab a frame from that video.", 'error')
        }
      }
      globalPrefs.value.inputImages = next
    }
    if (isVideoInputEntry(videoImages.startImage)) {
      try {
        videoImages.startImage = await grabFrameForEntry(videoImages.startImage as MediaItem, 'last')
      } catch (e: any) {
        console.error('Frame grab failed (start):', e)
        addToast(e?.response?.data?.detail || e?.message || "Couldn't grab a frame from that video.", 'error')
        videoImages.startImage = null
      }
    }
    if (isVideoInputEntry(videoImages.endImage)) {
      try {
        videoImages.endImage = await grabFrameForEntry(videoImages.endImage as MediaItem, 'first')
      } catch (e: any) {
        console.error('Frame grab failed (end):', e)
        addToast(e?.response?.data?.detail || e?.message || "Couldn't grab a frame from that video.", 'error')
        videoImages.endImage = null
      }
    }
  }

  videoNormalizeInFlight = run().finally(() => { videoNormalizeInFlight = null })
  return videoNormalizeInFlight
}

watch(
  () => [globalPrefs.value.inputImages, videoImages.startImage, videoImages.endImage],
  () => { normalizeVideoInputsToFrames() },
  { deep: true }
)

// Auto-deactivate remix on major prompt change (watcher must be after globalPrefs is defined)
watch(globalPrefs, () => {
  const newPrompt = globalPrefs.value.prompt
  if (!remixSource.value || remixPromptBaseline.value === null) return
  if (newPrompt === remixPromptBaseline.value) return
  // Skip during suppression window (after restore or remix-initiated prompt changes)
  if (Date.now() < remixDeactivateSuppressedUntil) {
    remixPromptBaseline.value = newPrompt
    return
  }

  if (remixDeactivateTimer) clearTimeout(remixDeactivateTimer)

  remixDeactivateTimer = setTimeout(() => {
    remixDeactivateTimer = null
    if (!remixSource.value || remixPromptBaseline.value === null) return
    // Re-check suppression inside the timeout too
    if (Date.now() < remixDeactivateSuppressedUntil) {
      remixPromptBaseline.value = globalPrefs.value.prompt
      return
    }

    const currentPrompt = globalPrefs.value.prompt
    const diff = calculateWordSetDifference(currentPrompt, remixPromptBaseline.value)
    if (diff >= REMIX_DEACTIVATE_THRESHOLD) {
      // Stash the remix for the dismissed interstitial, then clear active remix
      dismissedRemix.value = { ...remixSource.value }
      remixSource.value = null
    } else {
      remixPromptBaseline.value = currentPrompt
    }
  }, 600)
}, { deep: true })

// Inpaint source image (first image from inputImages)
const inpaintSourceImage = computed(() => {
  if (!globalPrefs.value.inputImages?.length) return null
  return globalPrefs.value.inputImages[0] || null
})

// Handle image update from MaskEditor. The object may carry prep fields
// (_flip/_crop/_scale/_extendPadding + _original*) from InpaintPrepRows —
// they ride along in inputImages[0] like MediaPicker prep does.
function handleInpaintImageUpdate(image: { path: string; filename?: string; hash?: string; mediaId?: number; [key: string]: any } | null) {
  if (image) {
    globalPrefs.value.inputImages = [image]
  } else {
    globalPrefs.value.inputImages = []
  }
}

// Inpaint reference images — extra refs the schema allows beyond the inpaint
// target (input_images max-items > 1 on a mask tool, e.g. Klein multi-ref).
// They live in their own prefs slot (inpaintRefImages) and are appended after
// the target in the input_images payload by the payload builder.
const inpaintRefConfig = computed(() => {
  if (!hasMask.value || !mediaInputConfig.value) return null
  if (mediaInputConfig.value.accept !== 'image') return null
  const extra = (mediaInputConfig.value.max ?? 1) - 1
  if (extra < 1) return null
  return {
    min: 0,
    max: extra,
    label: 'Reference images',
    description: mediaInputConfig.value.description,
  }
})

const inpaintRefItems = computed(() => globalPrefs.value.inpaintRefImages ?? [])

function updateInpaintRefItems(items: any[]) {
  globalPrefs.value.inpaintRefImages = items
}

// Every media entry path (drop, send-to-tool, restore, hop) writes into
// inputImages. On a mask tool the editor only ever shows inputImages[0], so
// overflow would ride along invisibly — move it into the refs slot instead
// (capped at the slot's capacity, like every other picker).
watch(() => globalPrefs.value.inputImages, (images) => {
  if (!hasMask.value || !images || images.length <= 1) return
  // Media-batch keeps its items in inputImages (one job per item) — leave it.
  if (globalPrefs.value.batchMode) return
  const overflow = images.slice(1)
  globalPrefs.value.inputImages = images.slice(0, 1)
  const cap = inpaintRefConfig.value?.max ?? 0
  if (cap > 0) {
    const existing = globalPrefs.value.inpaintRefImages ?? []
    globalPrefs.value.inpaintRefImages = [...existing, ...overflow].slice(0, cap)
  }
})

// Persist mask + paint-layer data URLs to IndexedDB (too large for localStorage).
// Keys are tool-scoped + db_guid-scoped so they don't leak across profiles/reinstalls.
const maskStorageKey = computed(() => tool.value ? makeToolDbKey(scopedToolId(tool.value.full_tool_id), 'mask') : null)

// Track if we've ever had a mask in this session (to avoid clearing on initial load)
const hadMaskInSession = ref(false)
let maskPersistTimeout: ReturnType<typeof setTimeout> | null = null
let pendingHoppedMask: { mask: string; imagePath: string } | null = null

// Set while applying a mask or paint layer another client stored.
let applyingRemoteMedia = false

// Watch maskDataUrl changes and persist (debounced)
watch([maskDataUrl, inpaintSourceImage], ([newMask, newImage], [oldMask]) => {
  const key = maskStorageKey.value
  if (!key) return
  if (applyingRemoteMedia || isSettlingRemoteChange()) return

  if (maskPersistTimeout) {
    clearTimeout(maskPersistTimeout)
    maskPersistTimeout = null
  }

  if (newMask && newImage?.path) {
    hadMaskInSession.value = true
    const imagePath = newImage.path
    maskPersistTimeout = setTimeout(() => {
      putBlob(key, { mask: newMask, imagePath }).catch(() => { /* ignore */ })
    }, 300)
  } else if (!newMask && (oldMask || hadMaskInSession.value)) {
    deleteBlob(key).catch(() => { /* ignore */ })
    hadMaskInSession.value = false
  }
})

// Load persisted mask when tool changes (only if image path matches)
watch([() => tool.value?.full_tool_id, inpaintSourceImage], async ([newFullToolId, currentImage]) => {
  if (!newFullToolId) return
  if (pendingHoppedMask && pendingHoppedMask.imagePath === currentImage?.path) {
    hadMaskInSession.value = true
    maskDataUrl.value = pendingHoppedMask.mask
    pendingHoppedMask = null
    return
  }
  const key = makeToolDbKey(scopedToolId(newFullToolId), 'mask')
  // An image another client changed may have its mask still on the way, so a
  // mismatch here only says what's stored is out of date, not that it's garbage.
  const remoteChange = applyingRemoteMedia || isSettlingRemoteChange()
  const stored = await getBlob<{ mask: string; imagePath: string }>(key).catch(() => null)
  // Bail if tool switched under us while the async load was in flight
  if (tool.value?.full_tool_id !== newFullToolId) return

  if (stored) {
    if (stored.imagePath === currentImage?.path) {
      hadMaskInSession.value = true
      maskDataUrl.value = stored.mask
    } else if (currentImage?.path) {
      // Image is different from when mask was painted, clear it
      if (!remoteChange) deleteBlob(key).catch(() => { /* ignore */ })
      maskDataUrl.value = null
    }
    // If currentImage is null/undefined, don't clear yet - wait for it to load
  } else if (currentImage?.path) {
    maskDataUrl.value = null
  }
}, { immediate: true })

// --- Paint layer persistence (per image slot, like mask) ---
// Paint layers are large data URLs that must NOT be stored in globalPrefs (quota risk).
// Each slot's paint layer is stored separately in IndexedDB keyed by tool + slot index.

let paintPersistTimeouts: Record<number, ReturnType<typeof setTimeout>> = {}

function getPaintStorageKey(slotIndex: number): string | null {
  if (!tool.value) return null
  return makeToolDbKey(scopedToolId(tool.value.full_tool_id), 'paint', slotIndex)
}

// Watch inputImages for paint layer changes and persist each slot separately
watch(() => globalPrefs.value.inputImages.map((img: any) => ({
  paintLayerDataUrl: img._paintLayerDataUrl,
  path: img._originalPath || img.path,
})), (newSlots, oldSlots) => {
  if (!tool.value) return
  // Inputs another client changed bring their paint layers with them, from the
  // server; what's in memory here says nothing about what's stored.
  if (applyingRemoteMedia || isSettlingRemoteChange()) return
  for (let i = 0; i < newSlots.length; i++) {
    const slot = newSlots[i]
    const oldSlot = oldSlots?.[i]
    if (slot.paintLayerDataUrl === oldSlot?.paintLayerDataUrl) continue

    const key = getPaintStorageKey(i)
    if (!key) continue

    if (paintPersistTimeouts[i]) {
      clearTimeout(paintPersistTimeouts[i])
    }

    if (slot.paintLayerDataUrl && slot.path) {
      const paint = slot.paintLayerDataUrl
      const imagePath = slot.path
      paintPersistTimeouts[i] = setTimeout(() => {
        putBlob(key, { paint, imagePath }).catch(() => { /* ignore */ })
      }, 300)
    } else if (!slot.paintLayerDataUrl) {
      deleteBlob(key).catch(() => { /* ignore */ })
    }
  }

  // Clean up slots that no longer exist
  if (oldSlots && oldSlots.length > newSlots.length) {
    for (let i = newSlots.length; i < oldSlots.length; i++) {
      const key = getPaintStorageKey(i)
      if (key) deleteBlob(key).catch(() => { /* ignore */ })
    }
  }
}, { deep: true })

// Another client painted or masked in this tab.
const stopFollowingStoredMedia = onNamespaceChange('blob', async (docKey) => {
  if (!tool.value) return
  const stem = docKeyFor(makeToolDbKey(scopedToolId(tool.value.full_tool_id), ''))
  if (!stem || !docKey.startsWith(stem)) return
  const part = docKey.slice(stem.length)
  applyingRemoteMedia = true
  try {
    if (part === 'mask') {
      const stored = await getBlob<{ mask: string; imagePath: string }>(maskStorageKey.value!).catch(() => null)
      maskDataUrl.value = stored && stored.imagePath === inpaintSourceImage.value?.path ? stored.mask : null
      hadMaskInSession.value = !!maskDataUrl.value
    } else if (part.startsWith('paint_')) {
      const slot = Number(part.slice('paint_'.length))
      const key = getPaintStorageKey(slot)
      const images = globalPrefs.value.inputImages
      if (key && images?.[slot]) {
        const stored = await getBlob<{ paint: string; imagePath: string }>(key).catch(() => null)
        const path = images[slot]._originalPath || images[slot].path
        const { _paintLayerDataUrl, ...rest } = images[slot]
        images[slot] = stored && stored.imagePath === path ? { ...rest, _paintLayerDataUrl: stored.paint } : rest
        globalPrefs.value.inputImages = [...images]
      }
    }
    await nextTick()
  } finally {
    applyingRemoteMedia = false
  }
})
onBeforeUnmount(stopFollowingStoredMedia)

// Restore paint layers from dedicated storage — called after initializeState
async function restorePaintLayers({ remoteChange = false } = {}) {
  if (!tool.value) return
  const fullToolId = tool.value.full_tool_id
  const images = globalPrefs.value.inputImages
  if (!images?.length) return

  let anyRestored = false
  for (let i = 0; i < images.length; i++) {
    if (images[i]._paintLayerDataUrl) continue

    const key = makeToolDbKey(scopedToolId(fullToolId), 'paint', i)
    const stored = await getBlob<{ paint: string; imagePath: string }>(key).catch(() => null)
    if (!stored) continue
    // Bail if tool switched under us
    if (tool.value?.full_tool_id !== fullToolId) return

    const itemPath = images[i]._originalPath || images[i].path
    if (stored.imagePath === itemPath) {
      images[i] = { ...images[i], _paintLayerDataUrl: stored.paint }
      anyRestored = true
    } else if (!remoteChange) {
      deleteBlob(key).catch(() => { /* ignore */ })
    }
  }
  if (anyRestored) {
    globalPrefs.value.inputImages = [...images]
  }
}

// Auto-select nearest aspect ratio when first reference image is added (for tools with aspect_ratio param)
watch(() => globalPrefs.value.inputImages, (newImages, oldImages) => {
  const wasEmpty = !oldImages || oldImages.length === 0
  const hasImages = newImages && newImages.length > 0
  if (!hasImages) return

  const firstImage = newImages[0]
  const oldFirst = oldImages?.[0]
  const firstChanged = wasEmpty || firstImage?.path !== oldFirst?.path || firstImage?.mediaId !== oldFirst?.mediaId

  if (firstChanged && firstImage?.width && firstImage?.height) {
    // Don't auto-snap during initial load (state is being restored)
    if (isInitialLoading.value) return
    // Snap aspect ratio to match first image unless the shape is pinned.
    if (hasAspectRatio.value && resolutionPolicy.value.followShape) {
      const nearestAR = findNearestAspectRatio(firstImage.width, firstImage.height)
      modelParams.value.aspect_ratio = nearestAR
    }
  }
}, { deep: true })

// Same auto-resolution snap for image-to-video tools, driven by the start frame.
// Frame tools store inputs in videoImages, not globalPrefs.inputImages, so they
// need their own watcher to keep the canvas matched to the dropped start frame.
watch(() => videoImages.startImage, (newStart, oldStart) => {
  if (!newStart?.width || !newStart?.height) return
  if (isInitialLoading.value) return
  const dimensionsResolved = !!oldStart && !oldStart.width && !!newStart.width
  if (dimensionsResolved && restoredStartAwaitingDimensions
    && newStart.mediaId === restoredStartAwaitingDimensions.mediaId
    && newStart.path === restoredStartAwaitingDimensions.path) {
    restoredStartAwaitingDimensions = null
    return
  }
  const changed = !oldStart
    || newStart.path !== oldStart.path
    || newStart.mediaId !== oldStart.mediaId
    // Dimensions just resolved (e.g. legacy frame backfilled by the picker) —
    // treat as a change so the canvas can match a frame that previously read 1×1.
    || dimensionsResolved
  if (!changed) return
  if (hasAspectRatio.value && resolutionPolicy.value.followShape) {
    modelParams.value.aspect_ratio = findNearestAspectRatio(newStart.width, newStart.height)
  }
})

// LoRA state — ref that syncs bidirectionally with the composable pool
import { useLoraPool } from '../composables/useLoraPool'
import { usePromptProgram, type EnhanceLevel } from '../composables/usePromptProgram'
import FluentSlotList from '../components/generation/FluentSlotList.vue'
import ToolElements from '../components/generation/ToolElements.vue'
import { useToolElements, provideToolElements, withoutElementInputs } from '../composables/useToolElements'
import FluentControl from '../components/generation/FluentControl.vue'
import { PROMPT_BRAND } from '../components/generation/promptBrand'
import { firstStage, promptVaries, promptWrites, stageTile, type PromptStage, fallbackNotice, isPrepareFailureCode, isSubmissionCurrent, programRunActions, shapePromptOptions, recordedWay, wayOptions } from '../utils/fluentSubmit'
import { serializePromptOptions, serializePromptChoices, runSetPrompting, runSetChoice, runSetSlot, runRemoveSlotVariant } from '../utils/promptAgentFluent'
import { useWildcards, useSegments } from '../composables/useWildcards'
import UseFromImage from '../components/generation/UseFromImage.vue'
import type { LoraPoolItem } from '../composables/useLoraPool'
import { disableUnavailableLoras } from '../utils/availableLoras'
const _loraPool = useLoraPool()
const toolLoras = ref<LoraPoolItem[]>([])

// Get enabled loras for job submission
function getToolEnabledLoras(): Array<{ lora: string; weight: number }> {
  return disableUnavailableLoras(toolLoras.value, availableLoraPaths.value)
    .filter(l => l.enabled && l.lora)
    .map(l => ({ lora: l.lora, weight: l.weight }))
}

// Post-processing chain — rides tool state / presets like the LoRA pool
const toolChain = ref<PostProcessingChain>(emptyChain())

// Track idle count for auto-stop feature (generations without user changes)
const foreverModeIdleCount = ref(0)

// Reset forever mode idle counter when user makes changes
// These are considered "user changes" that reset the counter:
// - Editing prompt or negative prompt
// - Changing input images/videos
// - Changing model parameters (except seed/randomizeSeed which are automated)
// - Changing LoRA selection/weights

function resetForeverModeIdleCount() {
  foreverModeIdleCount.value = 0
}

// Watch prompt changes
watch(() => globalPrefs.value.prompt, resetForeverModeIdleCount)

// Watch input images/videos changes
watch(() => globalPrefs.value.inputImages, resetForeverModeIdleCount, { deep: true })
watch(() => globalPrefs.value.inputVideos, resetForeverModeIdleCount, { deep: true })

// Watch model params changes (excluding seed-related fields)
watch(modelParams, (newParams, oldParams) => {
  // Skip if this is the initial load or if only seed/randomizeSeed changed
  if (!oldParams) return

  // Check if any non-seed parameter changed
  for (const key of Object.keys(newParams)) {
    if (key === 'seed' || key === 'randomizeSeed') continue
    if (newParams[key] !== oldParams[key]) {
      resetForeverModeIdleCount()
      return
    }
  }
}, { deep: true })

// Watch LoRA changes
watch(toolLoras, resetForeverModeIdleCount, { deep: true })

// Shared auto-delete duration
const { autoDeleteDuration, setAutoDeleteDuration } = useToolAutoDeleteDuration()


// Slideshow state
const slideshowState = reactive({
  active: false,
  totalCount: 0,
  startIndex: 0,
  pageProvider: null as any,
  randomized: false,
  randomSeed: null as number | null,
  autoAdvanceOnNew: false
})

const slideshowTotalCount = computed(() =>
  slideshowState.autoAdvanceOnNew
    ? (jobsManager?.slideshowCompletedTotal.value || 0)
    : slideshowState.totalCount
)

function enterSlideshow(params: any) {
  slideshowState.active = true
  slideshowState.totalCount = params.totalCount
  slideshowState.startIndex = params.startIndex
  slideshowState.pageProvider = params.pageProvider
  slideshowState.randomized = params.randomized
  slideshowState.randomSeed = params.randomSeed
  slideshowState.autoAdvanceOnNew = !!params.autoAdvanceOnNew
  enterSlideshowMode()
}

function exitSlideshow() {
  slideshowState.active = false
  exitSlideshowMode()
}

// The slideshow and the tool view are one place in the results. Whatever the
// slideshow last showed becomes the stage's current image, and the results
// rail scrolls to it, so closing the slideshow lands where it left off.
// Only the results slideshow takes part; a set's slideshow browses inside one
// result.
const jobsGridRef = ref<{ revealJob: (jobId: number) => Promise<boolean> } | null>(null)
const slideshowLastJob = ref<any | null>(null)
function jobForSlideshowItem(identity: number): any | null {
  const jobs: any[] = jobsManager?.sortedCompletedJobs.value || []
  // Slideshow items are keyed by asset, falling back to the media payload.
  return jobs.find((j: any) => j.result_asset_id === identity)
    || jobs.find((j: any) => j.result_asset_id == null && j.result_media_id === identity)
    || jobs.find((j: any) => jobsManager?.mediaData.value?.[j.result_media_id]?.asset_id === identity)
    || null
}
// The result on the slideshow's screen, for its part of the bar: the same
// auto-trash, generation time, Fluent and Remix as the result row.
function slideshowResult(item: any) {
  const identity = item ? assetIdOf(item) : null
  // Results the rail no longer holds (shifted out, or older history) come
  // from the jobs the slideshow was handed.
  const job = (identity != null ? jobForSlideshowItem(identity) : null)
    ?? jobsManager?.slideshowJobs.get(item?._slideshowItemKey) ?? null
  if (!job?.result_media_id) return null
  const expires = job.expires_at ? formatRemainingTime(job.expires_at) : null
  const time = jobsManager?.mediaGenerationTimes.value?.[job.result_media_id] ?? job.result_generation_time
  return {
    job,
    expires,
    soon: expiresSoon(expires),
    time: time ? Math.round(time * 10) / 10 : null,
    run: usableRun(job),
  }
}
// Keep. The server's broadcast names a batch's output set, not each picture's
// own job, so clear the clock here once the keep succeeds.
async function keepSlideshowResult(job: any) {
  if (await keepAsset(job.result_asset_id)) Object.assign(job, { expires_at: null, auto_delete_at: null })
}
// K keeps the result on screen, as its auto-trash clock does.
function slideshowContextKey(key: string, { item }: { item: any }) {
  if (key !== 'k') return null
  const result = slideshowResult(item)
  if (!result?.expires) return true
  void keepSlideshowResult(result.job)
  return 'Kept'
}
// Remix from the slideshow: back to the tool, with the image's settings.
function remixFromSlideshow(mediaId: number) {
  exitSlideshow()
  handleRemixMedia(mediaId)
}
function onSlideshowItem(identity: number | null) {
  if (!slideshowState.autoAdvanceOnNew || identity == null) return
  // Older history the rail doesn't hold has no tool-view position to keep.
  const job = jobForSlideshowItem(identity)
  if (job) slideshowLastJob.value = job
}
watch(() => slideshowState.active, async (active) => {
  if (active) { slideshowLastJob.value = null; return }
  const job = slideshowLastJob.value
  slideshowLastJob.value = null
  if (!job?.result_media_id) return
  // Stage: the hero shows it. Landing on the newest resumes following, as
  // arrow navigation does.
  clearStageLive()
  stagePinnedMediaId.value = stageCompletedJobs.value[0]?.id === job.id ? null : job.result_media_id
  await nextTick()
  await jobsGridRef.value?.revealJob(job.id)
})

// Handle compare from slideshow (source image compare)
async function handleCompareFromSlideshow({ leftMediaId, rightMediaId }: { leftMediaId: number, rightMediaId: number }) {
  // Don't exit slideshow - keep it active so we return to it when compare closes
  // Compare mode will overlay on top (higher z-index)
  await enterCompare({ leftMediaId, rightMediaId, returnTo: 'slideshow' })
}

// Open the remix source in slideshow
function openRemixSourceInSlideshow() {
  if (!remixSource.value) return
  openSingleImageSlideshow(remixSource.value.mediaId)
}

// Copy seed from remix source into current generation params
function handleRemixUseSeed() {
  if (remixSource.value?.seed == null) return
  modelParams.value.seed = remixSource.value.seed
  modelParams.value.randomizeSeed = false
}

// A remix replaces the prompt the agent's conversation was about. That conversation
// is the only copy of the old text the agent can read, and a model that fails an
// edit rewrites the prompt from it. Asking it not to isn't reliable, so don't send it.
function startAgentConversationOver(): Promise<void> {
  void promptMiniAgent.clearHistory()
  const resetHold = toolElements.holdForHandoff()
  const done = promptProgram.resetSession()
  void done.finally(() => {
    toolElements.endRestore(resetHold)
  })
  return done
}

// Use the remix source's original prompt. The intent is to reproduce the source,
// so restore the way (Fluent, Direct, Raw) and the enhance + translate settings it
// was generated with. The original prompt keeps its slots, which only Fluent reads,
// so an image that didn't record its way comes back in Fluent.
function handleRemixUsePrompt() {
  if (!remixSource.value) return
  startAgentConversationOver()
  globalPrefs.value.prompt = remixSource.value.promptSnippet
  const meta = remixSource.value.promptMetadata
  globalPrefs.value.promptOptions = {
    ...globalPrefs.value.promptOptions,
    ...wayOptions(recordedWay(meta?.prompt_way) ?? 'fluent'),
  }
  if (meta) {
    globalPrefs.value.promptOptions = {
      ...globalPrefs.value.promptOptions,
      autoImprove: {
        ...globalPrefs.value.promptOptions.autoImprove,
        enabled: !!meta.auto_improve_enabled,
        instructions: meta.auto_improve_instructions || '',
      },
      translate: {
        enabled: !!meta.translate_enabled,
        language: meta.translate_language || globalPrefs.value.promptOptions.translate?.language || 'zh-Hans',
      },
    }
  }
  suppressRemixDeactivation()
}

// Use the remix source's exact rendered prompt. Since the intent is to use the
// prompt verbatim, also turn off enhance + translate so it isn't rewritten.
function handleRemixUseExactPrompt() {
  if (remixSource.value?.renderedPrompt == null) return
  startAgentConversationOver()
  globalPrefs.value.prompt = remixSource.value.renderedPrompt
  globalPrefs.value.promptOptions = {
    ...globalPrefs.value.promptOptions,
    autoImprove: { ...globalPrefs.value.promptOptions.autoImprove, enabled: false },
    translate: { language: 'zh-Hans', ...globalPrefs.value.promptOptions.translate, enabled: false },
    // The exact prompt goes out as it was: Direct, so nothing reads it and varies it again.
    direct: true,
    raw: undefined,
  }
  suppressRemixDeactivation()
}

// Restore a dismissed remix
function handleRemixRestore() {
  if (!dismissedRemix.value) return
  remixSource.value = dismissedRemix.value
  dismissedRemix.value = null
  // Suppress detection for 30s so things settle after restore
  suppressRemixDeactivation()
}

// Dismissed remix interstitial expired
function handleRemixDismissedExpired() {
  dismissedRemix.value = null
}

// Use remix source image as reference image input
async function handleRemixUseImage() {
  if (!remixSource.value || !mediaInputConfig.value) return
  const mediaId = remixSource.value.mediaId
  try {
    const mediaItem = await getMediaItem(mediaId)
    if (!mediaItem?.file_path) return
    const refImage = {
      path: mediaItem.file_path,
      filename: mediaItem.file_path.split('/').pop() || mediaItem.file_hash,
      mediaId: mediaItem.id,
      hash: mediaItem.file_hash,
      width: mediaItem.width,
      height: mediaItem.height,
    }
    const existing = globalPrefs.value.inputImages || []
    const max = mediaInputConfig.value.max || 1
    const slotsAvailable = max - existing.length
    if (slotsAvailable > 0) {
      globalPrefs.value.inputImages = [...existing, refImage]
    } else {
      // Replace last slot
      globalPrefs.value.inputImages = [...existing.slice(0, max - 1), refImage]
    }
  } catch (err) {
    console.error('Failed to use remix image as reference:', err)
  }
}

function inputItemFromSource(source: any) {
  const path = source.file_path
  return {
    path,
    filename: path?.split('/').pop() || source.file_hash || `media-${source.media_id ?? 'input'}`,
    mediaId: source.media_id ?? undefined,
    hash: source.file_hash || `media-${source.media_id ?? path}`,
    width: source.width,
    height: source.height,
  }
}

// Watch for browser back button
watch(slideshowActive, (newValue) => {
  if (!newValue && slideshowState.active) {
    slideshowState.active = false
  }
})

// Error modal state
const errorModalJob = ref<any>(null)
const showErrorModal = ref(false)
const activeErrorModalJob = computed(() => {
  const captured = errorModalJob.value
  if (!captured) return null
  return jobsManager?.jobs.value?.find((j: any) => j.id === captured.id) ?? captured
})
const infoModalJobId = ref<number | null>(null)
const showInfoModal = ref(false)
const infoModalJob = computed(() => {
  if (!infoModalJobId.value || !jobsManager) return null
  return jobsManager.jobs.value.find((j: any) => j.id === infoModalJobId.value) || null
})


// Sync toolLoras ref <-> composable pool bidirectionally
let _syncingFromPool = false
let _syncingToPool = false

// When the composable pool changes, update the ref
watch(
  () => _loraPool.getAllItems(scopedToolId(fullToolIdFromProps)),
  (items) => {
    if (_syncingToPool) return
    _syncingFromPool = true
    toolLoras.value = items
    nextTick(() => { _syncingFromPool = false })
  },
  { deep: true, immediate: true }
)

// When the ref changes (e.g. from useToolState restore), sync to the pool
watch(toolLoras, (items) => {
  if (_syncingFromPool) return
  if (!fullToolIdFromProps) return
  _syncingToPool = true
  _loraPool.syncItemsToPool(scopedToolId(fullToolIdFromProps), items)
  nextTick(() => { _syncingToPool = false })
}, { deep: true })

// Note: parameterSchema is now provided by useToolSchemaFeatures composable


// Available LoRAs from the generator
const isRefreshingLoras = ref(false)

// A present path enum is authoritative even when empty: the last LoRA may
// have been deleted. An absent schema is still loading and cannot be checked.
const availableLoraPaths = computed<Set<string> | null>(() => {
  if (isRefreshingLoras.value) return null
  const paths = tool.value?.parameter_schema?.properties?.loras?.items?.properties?.path?.enum
  return Array.isArray(paths) ? new Set(paths) : null
})

watch([availableLoraPaths, toolLoras], ([paths, items]) => {
  const updated = disableUnavailableLoras(items, paths)
  if (updated === items) return
  toolLoras.value = updated
  // Persist immediately, including when the pool-to-ref sync is in progress.
  _loraPool.syncItemsToPool(scopedToolId(fullToolIdFromProps), updated)
})

const availableLoras = computed(() => {
  // Get LoRAs from the tool's parameter_schema
  if (!tool.value?.parameter_schema?.properties?.loras) return []

  const lorasSchema = tool.value.parameter_schema.properties.loras
  const pathEnum = lorasSchema.items?.properties?.path?.enum || []
  const nameEnum = lorasSchema.items?.properties?.name?.enum || []

  if (!pathEnum.length) return []

  // Build lora objects from the enums (trust the provider's enum list)
  const loras = pathEnum
    .map((path: string, i: number) => ({
      path,
      name: nameEnum[i] || path.split('/').pop()?.replace(/\.[^.]+$/i, '').replace(/_/g, ' ') || path,
    }))
  return loras.sort((a: any, b: any) => a.path.localeCompare(b.path))
})

async function refreshLoras() {
  if (!tool.value) return
  isRefreshingLoras.value = true
  try {
    // Extract provider ID from full_tool_id
    // Format: "provider_id:task_type:model_slug" (e.g., "comfyui:text-to-image:flux-dev")
    // Provider ID is just the first part
    const fullToolId = tool.value.full_tool_id
    const parts = fullToolId?.split(':') || []
    const providerId = parts.length >= 1 ? parts[0] : undefined

    // Refresh the provider's tools (triggers LoRA re-discovery)
    await refreshProviderTools(providerId)

    // Quietly fetch updated tool schema without triggering full loading state
    if (fullToolId) {
      const providerTool = await getProviderTool(fullToolId, { fresh: true })
      // Update only the parameter_schema which contains LoRA info
      tool.value = {
        ...tool.value,
        parameter_schema: providerTool.parameter_schema
      }
    }
  } catch (err) {
    console.error('Failed to refresh LoRAs:', err)
  } finally {
    isRefreshingLoras.value = false
  }
}

// LoRA upload config — extracted from x-accept-upload on the `loras` parameter
// in parameter_schema. Cloud tools emit it at the top level on the loras
// param; desktop / ComfyUI workflows historically nest it under
// items.properties.path. Check both, top-level first.
const loraUploadConfig = computed(() => {
  const lorasSchema = tool.value?.parameter_schema?.properties?.loras
  if (!lorasSchema) return null

  const cfg =
    lorasSchema['x-accept-upload'] ??
    lorasSchema.items?.properties?.path?.['x-accept-upload']
  if (!cfg) return null

  return {
    extensions: cfg.extensions || [],
    max_size: cfg.max_size || 0,
  }
})

// Upload a LoRA file
const loraPoolPanelRef = ref<InstanceType<typeof LoraPoolPanel> | null>(null)
const isUploadingLora = ref(false)
const loraUploadProgress = ref<number | null>(null)
const loraUploadFileName = ref<string | null>(null)

async function uploadLora(files: File[]) {
  if (!tool.value?.full_tool_id) return
  if (files.length === 0) return

  isUploadingLora.value = true
  isRefreshingLoras.value = true
  const errors: string[] = []
  let addedCount = 0

  try {
    for (let i = 0; i < files.length; i++) {
      const file = files[i]
      const label = files.length > 1 ? `${file.name} (${i + 1}/${files.length})` : file.name
      loraUploadFileName.value = label
      loraUploadProgress.value = 0

      try {
        const result = await uploadToTool(
          tool.value.full_tool_id!,
          'loras',
          file,
          (percent) => { loraUploadProgress.value = percent },
        )

        if (result.success && (result.installed_path || (result as any).lora_id)) {
          // Refresh schema so the new LoRA appears in availableLoras
          const fullToolId = tool.value.full_tool_id
          if (fullToolId) {
            const providerTool = await getProviderTool(fullToolId, { fresh: true })
            tool.value = {
              ...tool.value,
              parameter_schema: providerTool.parameter_schema
            }
          }

          // Cloud providers return an opaque lora_id; desktop providers return
          // installed_path. Either becomes the pool item's identifier key.
          const poolKey = (result as any).lora_id ?? result.installed_path!
          // For cloud LoRAs the key is an opaque UUID, so pass the original
          // filename as the display name. Desktop LoRAs leave it undefined
          // — the path-derived heuristic still renders nicely.
          const displayName = (result as any).lora_id ? file.name : undefined

          // Add to pool immediately — first one enabled, rest disabled
          await nextTick()
          loraPoolPanelRef.value?.addLoraByPath(poolKey, addedCount === 0, displayName)
          addedCount++
        } else {
          errors.push(`${file.name}: ${result.error || 'unknown error'}`)
        }
      } catch (err: any) {
        const message = err?.response?.data?.detail || err?.message || 'Upload failed'
        errors.push(`${file.name}: ${message}`)
      }
    }

    if (errors.length > 0) {
      addToast(`${errors.length} upload(s) failed: ${errors.join('; ')}`, 'error', 8000)
    }
  } finally {
    isUploadingLora.value = false
    loraUploadProgress.value = null
    loraUploadFileName.value = null
    isRefreshingLoras.value = false
  }
}

// Tool schema features composable - provides hasPrompt, hasLoras, mediaInputConfig, etc.
const {
  hasWidthHeight,
  hasAspectRatio,
  hasMegapixels,
  hasPrompt,
  hasMask,
  maskFormat,
  hasLoras,
  hasScaleFactor,
  hasUpscaleResolution,
  showUpscalePicker,
  scaleFactorConstraints,
  hasResolution,
  hasFrameCount,
  hasDuration,
  hasLyrics,
  allowedDurations,
  durationConfig,
  hasFps,
  fpsOptions,
  videoParamDefaults,
  hasVideoFrames,
  hasEndFrame,
  frameMinItems,
  frameConstraints,
  outputsVideo,
  outputsAudio,
  isFromScratch,
  mediaInputConfig,
  visualMediaInputConfigs,
  audioInputConfig,
  keyframesConfig,
  aspectRatioChoices,
  imageSizeChoices,
  parameterSchema,
  groupedGenericParams,
  promptPlaceholder,
  allowedDimensions,
  controlnetOptions,
} = useToolSchemaFeatures({
  tool,
  availableLoras,
})

// New version: with one library item in the tool's media slot, a result can
// become that item's next version instead of a new item. It's on by default for
// upscalers, the tools that make what you have better rather than something new.
// While it's on, each Run makes one result (no batch size, no Forever), and the
// result skips auto-markers and auto-delete: the item keeps its own.
const versionInputMediaId = computed<number | null>(() => {
  // A post-processing chain makes its own outputs after the run; versions
  // are for the run's result alone.
  if (globalPrefs.value.batchMode || toolChain.value.enabled) return null
  const items = (mediaInputItems.value || []) as any[]
  if (items.length !== 1) return null
  const id = Number(items[0]?.mediaId)
  return Number.isFinite(id) && id > 0 ? id : null
})
const versionOutputType = computed<'image' | 'video' | 'audio' | null>(() =>
  tool.value?.task_type === 'filter' ? null
    : outputsVideo.value ? 'video' : outputsAudio.value ? 'audio' : 'image')
const saveAsVersion = useSaveAsVersion(versionInputMediaId, versionOutputType)
const versionTarget = saveAsVersion.target
const isUpscaleTool = computed(() => {
  const types = tool.value?.task_types?.length ? tool.value.task_types : [tool.value?.task_type]
  return types.some((t: any) => t === 'upscale-image' || t === 'upscale-video')
})
const versionMode = computed<boolean>({
  get: () => uiState.value.saveAsVersion ?? isUpscaleTool.value,
  set: (on) => { uiState.value.saveAsVersion = on },
})
// Forever never makes versions; the choice waits until it stops.
const versioningNow = computed(() =>
  !!versionTarget.value && versionMode.value && !uiState.value.generateForeverMode)
// The version number a result became, when it became one.
const stageVersionNumber = computed<number | null>(() =>
  stageCurrentJob.value ? saveAsVersion.versionOf(stageCurrentJob.value) : null)

/** The submit fields that make a result this Asset's next version. */
function versionPayload(assetId: number | null) {
  return assetId == null ? {} : {
    auto_marker_ids: undefined,
    auto_delete_duration: undefined,
    output_disposition: 'revision',
    output_context_kind: 'asset',
    output_context_id: String(assetId),
  }
}

/** What trashing a result trashes: a version leaves its item, then goes. */
async function resultTrashTarget(mediaId: number | null | undefined, assetId: number): Promise<number | null> {
  return mediaId == null ? assetId : splitVersion(mediaId)
}
provide(RESULT_TRASH_TARGET, resultTrashTarget)

/** Save a result that became a version as its own item (the result's id when it's
 *  an item of its own already). */
async function splitVersion(mediaId: number): Promise<number | null> {
  try {
    const assetId = await saveAsVersion.splitIfVersion(mediaId)
    for (const job of jobsManager?.sortedCompletedJobs.value || []) {
      if (job.result_media_id === mediaId) Object.assign(job, { result_asset_id: assetId })
    }
    return assetId
  } catch (err) {
    console.error('Failed to save the version as its own item:', err)
    addToast('Couldn’t save that version as its own item', 'error')
    return null
  }
}

// Elements ---------------------------------------------------------------------------
// Attached elements send their checked images after the user's and add their LoRAs to the
// list, picked for the prompt (useToolElements.ts).
const elementsSupported = computed(() => hasPrompt.value)
const elementRefsAllowed = () => mediaInputConfig.value?.paramKey === 'input_images' && !globalPrefs.value.batchMode && !hasMask.value
const toolElements = useToolElements({
  globalPrefs,
  toolLoras,
  toolId: () => tool.value?.full_tool_id ?? null,
  taskType: () => tool.value?.task_type ?? null,
  maxRefs: () => (elementRefsAllowed() ? mediaInputConfig.value?.max ?? 0 : 0),
  refsAllowed: elementRefsAllowed,
  takesImages: () => mediaInputConfig.value?.paramKey === 'input_images',
  // The rows an element adds are its own: when it takes one out, it leaves the shared pool
  // too, so sibling tabs don't see it and it never reads as the user's later.
  removeLoraRows: (paths) => {
    const id = fullToolIdFromProps ? scopedToolId(fullToolIdFromProps) : null
    if (id) for (const path of paths) _loraPool.removeFromPool(id, path)
  },
  parameters: () => ({
    width: modelParams.value.width, height: modelParams.value.height, aspect_ratio: modelParams.value.aspect_ratio,
  }),
  projectId: () => projectScopeId.value ?? null,
  scopeKey: () => promptAgentScopeKey,
  profileId: () => promptAgentProfileId,
})
provideToolElements(toolElements)
// The hold a tool opened for a hop puts on its elements until loadPendingGeneration runs.
let startupHold: number | null = null

// Image edit → edit-style enhancement. Input images on a non-video tool mean the
// prompt is an instruction over those images, not a fresh scene to describe. The
// count drives backend routing (>0 → edit style) and "first/second image" phrasing.
// In batch mode inputImages is the batch list (one item PER job), so the per-job
// edit count is 1 — not the list length.
const enhanceInputImageCount = computed(() => {
  if (outputsVideo.value) return 0
  if (globalPrefs.value.batchMode) {
    return globalPrefs.value.batchField === 'input_images' ? 1 : 0
  }
  return (globalPrefs.value.inputImages?.length ?? 0) + toolElements.elementImageCount.value
})

// Prompt programs ----------------------------------------------------------------
// In Fluent the prompt is prepared once into a program and each run draws from it (no
// model call per image); Detail level says how much it adds, in Direct too. Raw uses no
// model, and with no chat model set up every run is Direct, as filled. See usePromptProgram.ts.
const rawMode = computed(() => !!globalPrefs.value.promptOptions?.raw)
const directMode = computed(() => !!globalPrefs.value.promptOptions?.direct)
// What a run actually does: Direct when chosen, and whenever there's no chat model.
const runsDirect = computed(() => !rawMode.value && (directMode.value || llmUnconfigured.value))
// Increase Detail, stored as Enhance: Off is Enhance off; Medium and High are its two
// levels (the setting predates Medium, so an enabled setting without a level is High).
const enhanceLevel = computed<EnhanceLevel>(() => {
  const ai = globalPrefs.value.promptOptions?.autoImprove
  return !ai?.enabled ? 'off' : ai.level === 'fill' ? 'fill' : 'expand'
})
// The prompt bar's agent names Increase Detail as the menu does (Off, Medium, High).
const AGENT_DETAIL_NAMES: Record<EnhanceLevel, string> = { off: 'off', fill: 'medium', expand: 'high' }
const promptProgram = usePromptProgram({
  toolId: computed(() => fullToolIdFromProps || null),
  prompt: computed(() => globalPrefs.value.prompt || ''),
  enabled: computed(() => !!hasPrompt.value && !rawMode.value && !runsDirect.value),
  projectId: projectScopeId,
  promptOptions: computed(() => globalPrefs.value.promptOptions),
  setPromptOptions: (next: any) => { globalPrefs.value.promptOptions = next },
  // Only in the window being used, and not while the caret is actively in the prompt box
  // (chatting in PromptAgentChat does NOT count as typing in the prompt box, so assistant
  // edits trigger Fluent prepare immediately after settle).
  prepareWhenFound: () => !isInitialLoading.value && stageViewActive.value && document.hasFocus()
    && !aiPromptEditorRef.value?.hasEditorFocus?.(),
  // Typing in the prompt box is read once it pauses, or the caret leaves the slot or the box.
  inPrompt: () => !!aiPromptEditorRef.value?.hasEditorFocus?.(),
  elements: () => toolElements.fluentContext(),
  scopeKey: () => promptAgentScopeKey,
  profileId: () => promptAgentProfileId,
  inputImageCount: enhanceInputImageCount,
})
// The newest image made in Fluent: the prompt it was sent with and its record (the prompt
// menu's developer view).
const lastFluentParams = computed<any | null>(() => {
  for (const job of stageCompletedJobs.value.slice(0, 20)) {
    const params = generationJobParams(job)
    if (params?.prompt_program && typeof params.prompt === 'string') return params
  }
  return null
})
const lastFluentPrompt = computed<string | null>(() => lastFluentParams.value?.prompt ?? null)
const lastFluentRun = computed<any | null>(() => lastFluentParams.value?.prompt_program ?? null)
// Suggest asks the project's chat model in this tab's Fluent session, as Prepare does.
const promptSuggestContext = computed(() => ({
  project_id: projectScopeId.value ?? null,
  scope_key: promptAgentScopeKey,
}))
// The tool finished loading: what's in the prompt box now is what to look up (and read).
watch(isInitialLoading, (loading) => { if (!loading) void promptProgram.lookup() })
// Fluent's "nothing was run" is about the prompt as it was: once the prompt, its mode or
// Fluent's state moves on, the message is no longer true.
watch(() => [globalPrefs.value.prompt, globalPrefs.value.promptOptions?.raw, globalPrefs.value.promptOptions?.direct, enhanceLevel.value],
  () => { if (submissionError.value?.endsWith('so nothing ran.')) submissionError.value = null })

// An earlier image's draws: what they can still do here.
function programRunActionsFor(run: any) {
  return programRunActions(run, {
    key: promptProgram.program.value?.key ?? null,
    replayKey: promptProgram.program.value?.replay_key ?? promptProgram.program.value?.key ?? null,
    status: promptProgram.status.value,
    world: {
      slots: promptProgram.slots.value,
      choices: promptProgram.choices.value,
      states: promptProgram.states.value,
      pools: promptProgram.pools.value,
    },
  })
}
// Use in your prompt: the image on stage, a result tile, Generation details, or wherever an
// image offers it. The list hangs from what opened it.
const useOpen = ref<{ run: any; anchor: DOMRect; stage?: boolean } | null>(null)
function openUse(run: any, at: Element | DOMRect, stage = false) {
  if (!run) return
  useOpen.value = { run, anchor: at instanceof Element ? at.getBoundingClientRect() : at, stage }
}
const stageRun = computed<any | null>(() => generationJobParams(stageCurrentJob.value)?.prompt_program ?? null)
const stageUse = computed(() => !!stageRun.value && programRunActionsFor(stageRun.value).use)
// Another image on stage: the list opened from the one before closes.
watch(() => stageCurrentJob.value?.id, () => { if (useOpen.value?.stage) useOpen.value = null })
/** An image's run, when it can offer Use here. */
function usableRun(job: any): any | null {
  const run = generationJobParams(job)?.prompt_program ?? null
  return run && programRunActionsFor(run).use ? run : null
}
// The result tiles' own action strip, and the menu on any of this view's images (a tile,
// the stage, the slideshow).
provide(RESULT_USE, {
  can: job => !!usableRun(job),
  open: (job, at) => openUse(usableRun(job), at),
})
useMediaMenuAction((mediaId) => {
  const job = allJobs.value.find((j: any) => j.result_media_id === mediaId)
  const run = job ? usableRun(job) : null
  return run ? { label: 'Use in your prompt', run: at => openUse(run, at) } : null
})

function replayProgramRun(run: any) {
  // Only against the program the image was made from: anything else isn't "same draws".
  if (!programRunActionsFor(run).replay) return
  const fixed = Object.fromEntries((run?.draws || []).map((d: any) => [d.id, d.value]))
  void submitJob({ countOverride: 1, programFixed: fixed })
}

// The prompt editor's slot was clicked, or just made: its row opens under the prompt.
function openPromptSlot(e: { n: number; words: string; rect: DOMRect }) {
  if (promptProgram.status.value !== 'off') promptProgram.openEditorSlot(e)
}


// Values used to evaluate x-constraints (SchemaParamGroup.vue, below). Frame
// state lives in videoImages/frameItems, and reference-audio state in
// globalPrefs.inputAudios (via audioInputItems) — neither is part of
// modelParams, so params like Kling's `sound` (constrained on `input_images`)
// or Fish Audio / Qwen3-TTS's `voice` (constrained on `input_audios`) need
// them available live too.
const constraintValues = computed(() => ({
  ...modelParams.value,
  ...(hasVideoFrames.value ? { input_images: frameItems.value } : {}),
  ...(audioInputConfig.value ? { input_audios: audioInputItems.value } : {}),
}))

// input_images isn't a GenericParam (it has its own MediaPicker, not a
// SchemaParamGroup row), so its constraint state — e.g. Kling: frames
// disabled while native audio is on — is resolved directly here rather than
// via the groupedGenericParams loop above.
const frameConstraintState = computed(() => resolveParamConstraints(frameConstraints.value, constraintValues.value))

// Converges any param with an active `disable` constraint + force_value to
// that value — regardless of whether the user changed the constraining param
// (e.g. dropped a frame) or the constrained param (e.g. toggled audio) first.
// Not gated by isInitialLoading: a restored preset/remix with an invalid
// combination (e.g. sound:true + a frame) must self-correct on load too.
watch([groupedGenericParams, constraintValues], () => {
  for (const group of groupedGenericParams.value) {
    for (const param of group.params) {
      const state = resolveParamConstraints(param.constraints, constraintValues.value)
      if (state.disabled && state.forceValue !== undefined && modelParams.value[param.name] !== state.forceValue) {
        modelParams.value[param.name] = state.forceValue
      }
    }
  }
}, { deep: true, immediate: true })

// Video output → cinematography enhancement. This is the AUTHORITATIVE signal
// (we know the task); the backend doesn't rely on recognizing the model string.
const enhanceIsVideo = computed(() => !!outputsVideo.value)

// Audio output → sound-focused enhancement (text-to-audio / music / sound /
// speech). Authoritative like enhanceIsVideo; keeps the enhancer from rewriting
// an audio prompt into a visual scene.
const enhanceIsAudio = computed(() => !!outputsAudio.value)

// Audio-conditioned video (LTX image+audio-to-video, lip-sync, avatar): the tool
// reproduces the supplied track rather than scoring the clip, so the enhancer must
// stop writing sound design and write the visible performance instead.
// A 'reference' clip (voice sample for speaker identity) doesn't count — the tool
// still writes its own audio there, so the prompt should still describe sound.
const enhanceAudioConditioned = computed(() =>
  audioInputConfig.value?.audioRole !== 'reference' &&
  !!audioInputConfig.value &&
  (globalPrefs.value.inputAudios?.length ?? 0) > 0
)

// image-to-video: the start frame, fed to the enhancer so the cinematography
// prompt animates the actual image. Only when it's a library item (has a mediaId).
const enhanceSourceMediaId = computed<number | null>(() =>
  videoImages.startImage?.mediaId ?? null
)
const enhanceUsesImage = computed(() => {
  const source: any = videoImages.startImage
  return !!(source?.path || source?.file_path || source?.filePath)
})
const enhanceIsMiniMaxH3 = computed(() => isMiniMaxH3VideoModel(toolModelString.value))

// Server-owned prompt warm pool: while generate-forever is running, tells the
// server how many LLM-enhanced prompt variants to keep ready so submits pick
// one up with zero added latency. Scoped to forever mode's own lifecycle
// (registers/tears down alongside it) - a single manual generation has no
// duty cycle to preserve, so it isn't speculated for here; it just goes
// through the normal enhance-at-submit path.
// Trigger words and notes for this tool's LoRAs.
const loraNotes = useLoraNotes(
  computed(() => tool.value?.full_tool_id ?? null),
  computed(() => !!tool.value?.parameter_schema?.properties?.loras),
)
watch(availableLoraPaths, () => { void loraNotes.refresh() })

function insertTriggerWord(word: string) {
  const prompt = globalPrefs.value.prompt || ''
  const updated = prompt.trim() ? `${word}, ${prompt}` : word
  globalPrefs.value.prompt = updated
  aiPromptEditorRef.value?.setPromptText?.(updated)
}

const { clear: clearPromptWarmPool } = usePromptWarmPool({
  generatorInstanceId,
  toolId: computed(() => tool.value?.full_tool_id ?? null),
  prompt: computed(() => globalPrefs.value.prompt),
  // Only the text-rewrite path with no source image can be pre-enhanced from
  // prompt text alone. Ideogram converts post-resolve, and i2v depends on the
  // frame, so neither is eligible. ToolView submits also carry a Fluent session
  // scope key (which bypasses the unscoped classic warm pool), so skip classic
  // warming whenever a scope key is present.
  autoImproveEnabled: computed(() =>
    !promptAgentScopeKey &&
    (globalPrefs.value.promptOptions?.autoImprove?.enabled ?? false) &&
    !llmUnconfigured.value &&
    enhanceMode.value === 'text' &&
    !enhanceUsesImage.value &&
    // H3 Context-IR depends on live duration/audio/keyframe parameters, not
    // prompt text alone, so it must be enhanced at submission time.
    !enhanceIsMiniMaxH3.value &&
    !rawMode.value &&
    !directMode.value &&
    // A prompt program runs without an LLM: nothing to pre-enhance.
    promptProgram.status.value === 'off'
  ),
  autoImproveInstructions: computed(() => globalPrefs.value.promptOptions?.autoImprove?.instructions ?? null),
  model: computed(() => toolModelString.value || null),
  isVideo: enhanceIsVideo,
  isAudio: enhanceIsAudio,
  inputImageCount: enhanceInputImageCount,
  audioConditioned: enhanceAudioConditioned,
  loras: computed(() => getToolEnabledLoras()),
  active: computed(() => !promptAgentScopeKey && (uiState.value.generateForeverMode ?? false)),
  concurrency: foreverConcurrency,
  projectId: projectScopeId,
})

// Tool state composable - provides state persistence, presets, and modified detection
const {
  activePreset,
  baseState,
  collapsedGroups,
  hasActivePreset,
  selectedPresetId,
  isModified,
  buildToolState,
  applyToolState,
  clearLocalStorageState,
  getGroupCollapsed,
  toggleGroupCollapsed,
  loadCollapsedGroups,
  loadAIPromptExpanded,
  saveAIPromptExpanded,
  loadActivePresetId,
  handlePresetSelect,
  handlePresetSaved,
  clearActivePreset,
  revertToBaseState,
  saveToActivePreset,
  initializeState,
  startWatchingChanges,
  stopWatching,
  flushPendingSaves,
  releaseHeldStateKeys,
  isSettlingRemoteChange,
  evictDeletedMedia,
} = useToolState({
  fullToolId: fullToolIdFromProps,
  scopedToolId: (projectSuffix || instanceSuffix) ? scopedToolId(fullToolIdFromProps) : undefined,
  tool,
  globalPrefs,
  modelParams,
  toolLoras,
  toolChain,
  uiState,
  saveToolState,
  focusedStateKey: () => aiPromptEditorRef.value?.$el?.contains?.(document.activeElement) ? 'prompt' : null,
  onRemoteInputs: () => { void restorePaintLayers({ remoteChange: true }) },
})

// A prompt edit from another client waits for the cursor to leave the field.
function handlePromptFocusOut(event: FocusEvent) {
  if (aiPromptEditorRef.value?.$el?.contains?.(event.relatedTarget as Node | null)) return
  releaseHeldStateKeys()
  // Fluent reads a changed prompt as soon as you're done typing, so the first run
  // usually doesn't wait. Same request as a run's, shared if both happen.
  promptProgram.doneTyping()
}

// Detail Level changes what the program writes, so read the prompt again right away,
// as when an edit is done (the prepared program for that level is reused if there is one).
function setDetailLevel(level: EnhanceLevel) {
  globalPrefs.value.promptOptions = {
    ...globalPrefs.value.promptOptions,
    autoImprove: { ...globalPrefs.value.promptOptions?.autoImprove, enabled: level !== 'off', ...(level !== 'off' ? { level } : {}) },
  }
}

// The prompt is done (Vim :w, Cmd/Ctrl+Enter): read it now. A pause in typing does the
// same (usePromptProgram's TYPING_IDLE_MS).
function preparePromptNow() {
  promptProgram.doneTyping()
}

// Another client changed this tab's other saved values.
const stopFollowingToolPrefs = [
  syncedStorage.subscribe(makeToolProfileKey(scopedToolId(fullToolIdFromProps), 'ui'), () => loadUIState()),
  syncedStorage.subscribe(makeToolDbKey(scopedToolId(fullToolIdFromProps), 'video_images'), () => loadVideoImages()),
  syncedStorage.subscribe(makeToolDbKey(scopedToolId(fullToolIdFromProps), 'remix'), () => loadRemixState()),
]
onBeforeUnmount(() => stopFollowingToolPrefs.forEach(stop => stop()))

// Upscale resolution picker value
const resolutionPickerValue = computed(() => ({
  resolutionMode: modelParams.value.resolutionMode || 'relative',
  scaleFactor: modelParams.value.scaleFactor || 2,
  targetResolution: modelParams.value.targetResolution || 1080
}))

function onResolutionPickerUpdate(value: { resolutionMode: 'relative' | 'pixels', scaleFactor: number, targetResolution: number }) {
  modelParams.value.resolutionMode = value.resolutionMode
  modelParams.value.scaleFactor = value.scaleFactor
  modelParams.value.targetResolution = value.targetResolution
}

// Get input image dimensions for upscale
const inputImageHeight = computed(() => {
  if (globalPrefs.value.inputImages?.length > 0) {
    return globalPrefs.value.inputImages[0]?.height || null
  }
  return null
})

const inputImageWidth = computed(() => {
  if (globalPrefs.value.inputImages?.length > 0) {
    return globalPrefs.value.inputImages[0]?.width || null
  }
  return null
})

const finalResolution = computed(() => {
  if ((modelParams.value.resolutionMode || 'relative') === 'relative' && inputImageHeight.value && inputImageWidth.value) {
    const shortEdge = Math.min(inputImageWidth.value, inputImageHeight.value)
    return Math.round(shortEdge * (modelParams.value.scaleFactor || 2))
  }
  return modelParams.value.targetResolution || 1080
})

// Keyframes live in modelParams under the schema's param name (persisted with
// the tool state); the strip edits rich display items, the payload builder
// sends the schema's wire shape.
const keyframeItems = computed<KeyframeItem[]>(() => {
  const cfg = keyframesConfig.value
  const value = cfg ? modelParams.value[cfg.name] : null
  return Array.isArray(value) ? value : []
})
const keyframesDuration = computed(() => {
  const cfg = keyframesConfig.value
  const value = cfg ? Number(modelParams.value[cfg.durationParam]) : NaN
  return Number.isFinite(value) && value > 0 ? value : (durationConfig.value?.default || 5)
})

function restoreKeyframes(data: any) {
  const cfg = keyframesConfig.value
  if (!cfg) return
  modelParams.value[cfg.name] = keyframesFromWire(data?.[cfg.name], data?.[`${cfg.name}_media_ids`], keyframesDuration.value)
}

// Touch has no drag: a keyframe's menu moves it into Reference Images.
function onKeyframeToReferences(mediaId: number) {
  const config = visualMediaInputConfigs.value.find(c => c.paramKey === 'input_images')
  if (!config) return
  const current = mediaItemsForConfig(config)
  if (current.length >= config.max) {
    addToast(`Reference Images holds up to ${config.max}`, 'error')
    return
  }
  getMediaItem(mediaId).then((media: any) => {
    updateMediaItemsForConfig(config, [...current, {
      path: media.file_path, filename: media.filename || media.file_path?.split('/').pop(),
      hash: media.file_hash, mediaId: media.id, width: media.width, height: media.height,
    }])
  }).catch(() => addToast("Couldn't add that to Reference Images", 'error'))
}

/** Whether this many images Run sends fill the image slot (its minimum, at least one). */
function inputImagesSatisfied(count: number): boolean {
  const config = mediaInputConfig.value?.paramKey === 'input_images' ? mediaInputConfig.value : null
  return count >= Math.max(1, config?.min ?? 1)
}

// Schema-driven field validation checks
// Maps parameter_schema field names to UI state validation
const inputFieldChecks: Record<string, () => boolean> = {
  'input_images': () => {
    // For videoFramePicker, check videoImages state
    if (hasVideoFrames.value) return !!videoImages.startImage
    if (globalPrefs.value.batchMode) return globalPrefs.value.inputImages?.length > 0
    // The elements' checked images count: a tool that needs one image can run on an element's
    // pick alone. Every image Run sends counts against the slot's minimum.
    return inputImagesSatisfied((globalPrefs.value.inputImages?.length ?? 0) + toolElements.elementImageCount.value)
  },
  'input_videos': () => {
    const config = visualMediaInputConfigs.value.find(c => c.paramKey === 'input_videos')
    // A zero schema minimum means this typed section is optional, but when it
    // satisfies an anyOf branch it still has to contain an actual reference.
    return globalPrefs.value.inputVideos?.length >= Math.max(1, config?.min ?? 1)
  },
  'input_audios': () => globalPrefs.value.inputAudios?.length >= Math.max(1, audioInputConfig.value?.min ?? 1),
  'mask': () => !!maskDataUrl.value,
  'prompt': () => true, // Prompts are always optional (unconditional generation)
  'negative_prompt': () => true, // Always optional
}

/**
 * Rules the TASK TYPE imposes, above the per-field checks. A task type is an
 * interface the app understands on its own — `outpaint-image` means "grows a
 * canvas by these four percentages" whatever tool implements it — so a rule
 * like "at least one edge must be expanded" is knowable here without the tool
 * having to encode it. See utils/taskTypeValidation.ts.
 */
const taskTypeValidation = computed(() =>
  validateTaskType(
    tool.value?.task_type ?? tool.value?.task_types?.[0],
    (modelParams.value ?? {}) as Record<string, unknown>
  )
)

/** Why the submit button is dead, when the reason is a task-type rule. */
const submitBlockedReason = computed(() => taskTypeValidation.value.reason)

// Keyframes (x-control: keyframes) satisfy a requirement only when some are pinned.
function fieldCheck(field: string): (() => boolean) | undefined {
  if (keyframesConfig.value?.name === field) return () => keyframeItems.value.length > 0
  return inputFieldChecks[field]
}

// Can submit check - schema-driven validation
const canSubmit = computed(() => {
  if (!tool.value || !outputFolder.value) return false

  // Check all required fields from parameter_schema
  const required = tool.value.parameter_schema?.required || []
  for (const field of required) {
    const check = fieldCheck(field)
    if (check && !check()) return false
  }

  if (keyframesConfig.value && keyframesProblems(keyframeItems.value, keyframesDuration.value, keyframesConfig.value).length) {
    return false
  }

  // Standard JSON Schema cross-field alternatives. A reference-to-video tool
  // uses this to require at least one non-empty typed reference array without
  // falsely requiring every media type.
  const anyOf = tool.value.parameter_schema?.anyOf
  if (Array.isArray(anyOf) && anyOf.length > 0) {
    const branchSatisfied = anyOf.some((branch: any) => {
      const fields = Array.isArray(branch?.required) ? branch.required : []
      return fields.length > 0 && fields.every((field: string) => {
        const check = fieldCheck(field)
        return check ? check() : true
      })
    })
    if (!branchSatisfied) return false
  }

  if (!taskTypeValidation.value.ok) return false

  return true
})

// Job counts from jobs manager
const allJobs = computed(() => jobsManager?.allJobs.value || [])
// The drawer always starts half-open so the prompt and the first controls show.
// An empty tool gives the form most of the screen; once there is a result the
// half height shrinks to what the hero's matte can spare (see the drawer's
// half-fraction), so the first result settles the drawer without shrinking
// the picture.
watch(() => allJobs.value.length, (n, prev) => {
  if (prev === 0 && n > 0) toolDrawerRef.value?.open('half')
})

// Keep the stage pin honest as the completed-jobs list changes. Declared here
// (after jobsManager) so the watch's initial getter run doesn't hit the TDZ of
// jobsManager.
watch(stageCompletedJobs, (list: any[], prevList: any[] = []) => {
  // Drop a stale stage pin if the pinned job left the list (dismissed) → resume
  // following newest.
  if (stagePinnedMediaId.value != null && !list.some((j: any) => j.result_media_id === stagePinnedMediaId.value)) {
    stagePinnedMediaId.value = null
    return
  }
  // Auto-advance: when a new completed job arrives at the head and the user was
  // viewing the previous newest — either following (pin null) or explicitly
  // pinned to what was the head — follow the new newest by clearing the pin.
  // Without this, clicking/arrowing to the newest image pins it and freezes the
  // hero, so later arrivals never advance.
  const newHeadId = list[0]?.id
  const prevHeadId = prevList[0]?.id
  if (newHeadId != null && newHeadId !== prevHeadId) {
    const wasOnNewest = stagePinnedMediaId.value == null ||
      stagePinnedMediaId.value === prevList[0]?.result_media_id
    if (wasOnNewest) stagePinnedMediaId.value = null
  }
})

// Live-preview follow + settle. A job entering 'processing' takes the live
// hero when the user is following newest; when the live job settles the hero
// hands back through the normal pin/follow path above.
watch(allJobs, (jobs: any[], prev: any[] = []) => {
  if (stageLiveJobId.value != null) {
    const live = (jobs || []).find((j: any) => j.id === stageLiveJobId.value)
    if (!live || live.status !== 'processing') {
      // The job you were WATCHING is the one you get. Whether you were
      // following or inspecting when you selected it, its finished media is
      // what should land on the hero — a watched generation that completes
      // and then shows some other result reads as the hero jumping at random.
      // (Pinning the head is harmless: auto-advance treats pin-on-head as
      // "was on newest", so later arrivals still advance.)
      if (live?.status === 'completed' && live.result_media_id) {
        stagePinnedMediaId.value = live.result_media_id
      }
      clearStageLive()
    }
  }
  if (stageLiveJobId.value == null && layoutMode.value === 'stage') {
    const prevProcessing = new Set(
      (prev || []).filter((j: any) => j.status === 'processing').map((j: any) => j.id)
    )
    const fresh = (jobs || []).find(
      (j: any) => j.status === 'processing' && !prevProcessing.has(j.id)
    )
    if (fresh && stagePinnedMediaId.value == null) {
      stageLiveJobId.value = fresh.id
    } else if (stageCompletedJobs.value.length === 0) {
      // First generation on an empty stage: there is nothing else the hero
      // could be showing, so adopt whatever is sampling even if this client
      // missed the queued→processing transition (e.g. the view mounted
      // mid-job). Without this the strip shows progress the hero doesn't.
      const anyProcessing = (jobs || []).find((j: any) => j.status === 'processing')
      if (anyProcessing) stageLiveJobId.value = anyProcessing.id
    }
  }
})
const queuedJobsCount = computed(() => {
  const jobs = jobsManager?.jobs.value
  if (!jobs) return 0
  return jobs.filter((j: any) => ['queued', 'assigned'].includes(j.status)).length
})

// OS Detection
const isMac = computed(() => navigator.platform.toUpperCase().indexOf('MAC') >= 0)

// Methods
// --- Output size: policy → width/height ------------------------------------
// The tool remembers a shape and size (uiState.resolutionPolicy); either may
// follow the first input image. applyResolutionPolicy() is the only writer of
// modelParams.width/height from the picker side. See utils/resolutionPolicy.ts.


const schemaPropsForResolution = computed(() => parameterSchema.value?.properties)
// Image jobs are planned by the shared sizing rules (crop shapes, frame-aware
// edits); video keeps the model's native sizes.
const resolveOptions = computed(() => ({ planned: !outputsVideo.value }))

const resolutionPolicy = computed<ResolutionPolicy>({
  get: () => {
    const saved = uiState.value.resolutionPolicy
    if (saved) return saved
    const base = defaultResolutionPolicy(schemaPropsForResolution.value, !isFromScratch.value)
    return policyFromLegacyLocks(base, !!uiState.value.resolutionLockSize, !!uiState.value.resolutionLockArea)
  },
  set: (value: ResolutionPolicy) => {
    uiState.value.resolutionPolicy = value
    delete uiState.value.resolutionLockSize
    delete uiState.value.resolutionLockArea
  },
})

// Extend padding changes the effective size of the first image; MediaPicker
// reports it through suggest-resolution (non-manual) and we prefer it here.
const drivingOverride = ref<ImageDims | null>(null)
const drivingImage = computed<ImageDims | null>(() => {
  if (modelParams.value.references_only) return null
  if (drivingOverride.value) return drivingOverride.value
  const src: any = hasVideoFrames.value ? videoImages.startImage : globalPrefs.value.inputImages?.[0]
  if (!src || !(src.width > 0) || !(src.height > 0)) return null
  const name = src.filename || (typeof src.path === 'string' ? src.path.split('/').pop() : undefined)
  return { width: src.width, height: src.height, name }
})

function setResolutionPolicy(p: ResolutionPolicy) {
  resolutionPolicy.value = p
  applyResolutionPolicy()
}

/**
 * Recompute width/height from the policy. The picker shows the result (dims,
 * shape glyph, lock tag), so an image-driven change needs no announcement.
 */
function applyResolutionPolicy() {
  if (!hasWidthHeight.value && !allowedDimensions.value) return
  const r = resolveResolution(resolutionPolicy.value, drivingImage.value, schemaPropsForResolution.value, resolveOptions.value)
  modelParams.value.width = r.width
  modelParams.value.height = r.height
}

// Width/height re-resolve whenever the driving image changes: a new first
// image, a start frame, or dimensions arriving late for a restored input.
watch(drivingImage, (img, prev) => {
  if (isInitialLoading.value) return
  if (!!img === !!prev && img?.width === prev?.width && img?.height === prev?.height && img?.name === prev?.name) return
  applyResolutionPolicy()
})
// Once the tool has loaded its state, make width/height agree with the policy,
// including for an image a handoff (send-to-tool) landed during loading.
watch(isInitialLoading, (loading) => {
  if (loading) return
  applyResolutionPolicy()
})

// Width/height written by something other than the picker (preset, remix,
// typed schema field) become the policy's fixed values. Follow flags are left
// alone, so an image still wins where the policy says it should.
watch(() => [modelParams.value.width, modelParams.value.height], ([w, h]) => {
  if (isInitialLoading.value) return
  if (!hasWidthHeight.value && !allowedDimensions.value) return
  const wn = Number(w), hn = Number(h)
  if (!(wn > 0) || !(hn > 0)) return
  const r = resolveResolution(resolutionPolicy.value, drivingImage.value, schemaPropsForResolution.value, resolveOptions.value)
  if (r.width === wn && r.height === hn) return
  uiState.value.resolutionPolicy = policyWithDims(resolutionPolicy.value, wn, hn)
})

function dimensionsForAreaAndAspect(area: number, aspect: number): { width: number; height: number } | null {
  if (!Number.isFinite(area) || !Number.isFinite(aspect) || area <= 0 || aspect <= 0) return null
  const height = Math.max(1, Math.round(Math.sqrt(area / aspect)))
  const width = Math.max(1, Math.round(height * aspect))
  return { width, height }
}

/** An explicit size request (agent tool call): pin it. */
function onResolutionUpdate(width: number, height: number) {
  setResolutionPolicy({ ...policyWithDims(resolutionPolicy.value, width, height), followShape: false, followSize: false })
}

// MediaPicker actions on an input item.
function onSuggestResolution(dims: { width: number; height: number } | null, options?: { manual?: boolean }) {
  if (!hasWidthHeight.value && !allowedDimensions.value) return
  if (options?.manual) {
    // "Set canvas to this image's size": pin it.
    if (!dims) return
    setResolutionPolicy({ ...policyWithDims(resolutionPolicy.value, dims.width, dims.height), followShape: false, followSize: false })
    return
  }
  // Extend padding changed the first image's effective size.
  drivingOverride.value = dims && dims.width > 0 && dims.height > 0
    ? { ...dims, name: drivingImage.value?.name }
    : null
  applyResolutionPolicy()
}

function onSuggestAspect(dims: { width: number; height: number } | null) {
  if (!dims) return
  if (hasWidthHeight.value || allowedDimensions.value) {
    const choices = allowedDimensions.value ? tierGroups(allowedDimensions.value).map(g => g.ratio) : undefined
    setResolutionPolicy({ ...resolutionPolicy.value, ratio: nearestRatio(dims.width, dims.height, choices), followShape: false })
  }
  if (hasAspectRatio.value) {
    modelParams.value.aspect_ratio = findNearestAspectRatio(dims.width, dims.height)
  }
}

function generateRandomSeed() {
  return Math.floor(Math.random() * 4294967296)
}

// Get URL for source image (used by MaskEditor)
function getSourceImageUrl(image: { path?: string; filename?: string; hash?: string }): string {
  // If image has a hash property, it's from the media library - use original file
  if (image.hash) {
    return getMediaFileUrl(image.hash)
  }
  // If path is an absolute file path (starts with /), use the file endpoint
  if (image.path?.startsWith('/')) {
    const profileId = getCurrentProfileId()
    const pin = getCachedPin(profileId)
    let url = `${getApiBase()}/generate/reference-file?path=${encodeURIComponent(image.path)}&profile=${encodeURIComponent(profileId)}`
    if (pin) url += `&pin=${encodeURIComponent(pin)}`
    return url
  }
  // Otherwise assume path is a hash
  if (image.path) {
    return getMediaFileUrl(image.path)
  }
  // Fallback to filename as hash
  if (image.filename) {
    return getMediaFileUrl(image.filename)
  }
  return ''
}

// Get current state for preset picker (subset of full state)
function getCurrentState() {
  return {
    width: modelParams.value.width,
    height: modelParams.value.height,
    cfg: modelParams.value.cfg,
    steps: modelParams.value.steps,
    sampler: modelParams.value.sampler,
    scheduler: modelParams.value.scheduler,
    shift: modelParams.value.shift,
    denoise: modelParams.value.denoise,
    // A preset is a tool setup: the LoRA rows elements added stay with the elements.
    loras: toolLoras.value.filter(l => !toolElements.ownedLoraPaths().has(l.lora)),
    prompt: globalPrefs.value.prompt,
    negative_prompt: modelParams.value.negative_prompt,
    promptOptions: globalPrefs.value.promptOptions,
    agentInstructions: globalPrefs.value.agentInstructions || '',
    postProcessingChain: toolChain.value,
  }
}

// Note: handlePresetSelect, handlePresetSaved, clearActivePreset, revertToBaseState,
// saveToActivePreset, saveAsToolDefaults are now provided by useToolState composable
const { track: trackTelemetry } = useTelemetry()

function onPresetSelect(preset: any) {
  const prevPrompt = (globalPrefs.value.prompt || '').trim()
  handlePresetSelect(preset)
  const nextPrompt = (globalPrefs.value.prompt || '').trim()
  if (nextPrompt !== prevPrompt) {
    void promptProgram.resetSession()
  }
}

function handleResetToDefaults() {
  trackTelemetry('params_reset', { _toolId: tool.value?.full_tool_id }, 'generation')
  clearActivePreset()
  remixSource.value = null
  void promptProgram.resetSession()
}

function handleRevertToBaseState() {
  trackTelemetry('preset_reverted', {
    _toolId: tool.value?.full_tool_id,
    _presetId: activePreset.value?.id,
  }, 'generation')
  const prevPrompt = (globalPrefs.value.prompt || '').trim()
  revertToBaseState()
  const nextPrompt = (globalPrefs.value.prompt || '').trim()
  if (nextPrompt !== prevPrompt) {
    void promptProgram.resetSession()
  }
}

// Load data
async function loadOutputFolder() {
  try {
    const params = {}
    if (projectScopeId.value != null) {
      params.project_id = projectScopeId.value
    }
    const response = await axios.get(`${API_BASE}/generate/folder`, { params })
    outputFolder.value = response.data.path
    globalPrefs.value.folder_path = response.data.path
  } catch (err) {
    console.error('Failed to load output folder:', err)
  }
}

// Set on unmount; load and mount work resuming after it attaches nothing.
let viewDisposed = false

async function loadTool(forceReload = false, silent = false) {
  const fullToolId = props.fullToolId
  if (!fullToolId) {
    error.value = { message: 'No tool ID provided' }
    isInitialLoading.value = false
    return
  }

  // Skip loading if we already have this tool loaded (e.g., returning via KeepAlive)
  if (!forceReload && tool.value && tool.value.full_tool_id === fullToolId) {
    return
  }

  // The full-screen spinner is a first-load affordance. Background reconnect
  // retries run silently so the existing error state stays put rather than
  // flickering to the spinner every cycle.
  if (!silent) {
    isInitialLoading.value = true
    error.value = null
  }

  try {
    // Load provider tool descriptor; tolerate state fetch failures
    const providerTool = await getProviderTool(fullToolId, { fresh: forceReload })
    const toolState = await getToolState(fullToolId).catch(() => ({ state: {} as Record<string, any> }))
    tool.value = buildToolWithState(providerTool, toolState.state || {})
    error.value = null
  } catch (err: any) {
    console.error('Failed to load tool:', err)
    const statusCode = err?.response?.status
    error.value = { message: 'Failed to load tool', statusCode }
    isInitialLoading.value = false
    if (!viewDisposed) scheduleLoadRetry()
    return
  }
  if (viewDisposed) return

  // Load output folder and init job manager in parallel
  await Promise.all([
    loadOutputFolder(),
    jobsManager.init()
  ])
  if (viewDisposed) return

  // Apply tool schema defaults directly (tools are the single source of truth)
  const toolDefaults = getToolDefaults(tool.value.parameter_schema)

  // Apply defaults to modelParams
  Object.assign(modelParams.value, toolDefaults)

  // Constrained tools: start on a pair the model accepts (the policy default
  // picks the most square one).
  if (allowedDimensions.value) {
    const seed = defaultResolutionPolicy(parameterSchema.value?.properties, !isFromScratch.value)
    const r = resolveResolution(seed, null, parameterSchema.value?.properties, resolveOptions.value)
    modelParams.value.width = r.width
    modelParams.value.height = r.height
  }

  // Initialize state from preset or tool defaults (via composable)
  const savedPresetId = loadActivePresetId()
  await initializeState(savedPresetId)
  if (viewDisposed) return

  // Load presets for the agent's state_context (fire-and-forget).
  refreshAgentPresets()

  // Ensure seed
  if (!modelParams.value.seed) {
    modelParams.value.seed = generateRandomSeed()
  }

  // Load UI state (forever mode settings, etc.) from localStorage
  loadUIState()
  preferencesLoaded.value = true

  // Restore paint layers from dedicated storage (saved separately due to size).
  // Fire-and-forget — paint layers reapply async; other init work shouldn't wait.
  void restorePaintLayers()

  // Load AI prompt improver expanded state from localStorage (tool-specific, overrides generic UI state)
  uiState.value.aiPromptExpanded = loadAIPromptExpanded()

  // Load collapsed groups state from localStorage
  loadCollapsedGroups()

  // Load video images for image-to-video tools
  loadVideoImages()

  // Load persisted inspiration state
  loadRemixState()

  // Set video-specific defaults (for tools with duration param). Shared with
  // the chain-step panel via videoParamDefaults — one source of truth.
  if (hasDuration.value) {
    if (modelParams.value.duration == null) {
      modelParams.value.duration = videoParamDefaults.value.duration
    }
    if (hasFps.value && !modelParams.value.fps) {
      modelParams.value.fps = videoParamDefaults.value.fps
    }
  }

  // Set video-specific defaults (for tools with frame_count param, legacy VACE)
  if (hasFrameCount.value) {
    if (!modelParams.value.frameCount) {
      modelParams.value.frameCount = frameCountConfig.value.default
    }
    if (!modelParams.value.fps) {
      modelParams.value.fps = fpsOptions.value[0] || 16
    }
  }

  // Start watching for changes to save to localStorage (via composable)
  startWatchingChanges()

  isInitialLoading.value = false

  // Check for pending input from "Send to Tool" action
  loadPendingInput()

  // A hop is landing (on the next tick): the elements wait for it, so they pick once, after it
  // has restored the shot. loadPendingGeneration takes its own hold, then lets go of this one.
  // (A Remix takes its own hold below, in this same tick.)
  if (route.query.loadGeneration && startupHold == null) startupHold = toolElements.holdForHandoff()

  // Check for pending generation config from "Generate more like this" action
  nextTick(() => {
    loadPendingGeneration()
    loadPresetFromQuery()
  })

  // Check for remixFrom query param (also supports legacy inspireFrom/loadFromMedia)
  const remixMediaId = (route.query.remixFrom || route.query.inspireFrom || route.query.loadFromMedia) as string | undefined
  if (remixMediaId) {
    loadRemix(remixMediaId)
  }

  if (toolAvailability.value !== 'available') {
    startAvailabilityPolling()
  } else {
    stopAvailabilityPolling()
  }
}

/** Attach elements by their library media (Send to tool), at the version the library shows. */
async function attachSentElements(mediaIds: number[]) {
  for (const mediaId of mediaIds) {
    try {
      const { data } = await axios.get(`/api/elements/by-media/${mediaId}`)
      toolElements.attach({ asset_id: data.asset_id, revision_id: data.revision_id, name: data.name, kind: data.kind, media_id: data.cover?.media_id || mediaId })
    } catch (e) {
      console.warn('[elements] could not attach a sent element', e)
    }
  }
}

// Load pending input from sessionStorage (used when sending media to this tool)
function loadPendingInput() {
  if (!route.query.loadInput || !tool.value) {
    return
  }

  const storageKey = makeToolDbKey(scopedToolId(tool.value.full_tool_id), 'pending_input')
  const pendingInput = sessionStorage.getItem(storageKey)
  if (!pendingInput) {
    return
  }

  try {
    const config = JSON.parse(pendingInput)
    sessionStorage.removeItem(storageKey)

    // Elements sent from the library: attached in the Elements section.
    if (Array.isArray(config.elements)) {
      void attachSentElements(config.elements)
      const restQuery = { ...route.query }
      delete restQuery.loadInput
      router.replace({ query: restQuery })
      return
    }

    // Media-batch: multi-select Send to Tool marked this slot as a batch. Enter
    // batch mode — items live in inputImages/inputVideos, Run submits one job
    // per item, prep is uniform across the batch.
    if (config.mode === 'batch' && Array.isArray(config.items) && config.items.length > 0) {
      const items = config.items.map((m: any) => ({
        path: m.path,
        filename: m.filename || m.hash,
        hash: m.hash,
        mediaId: m.mediaId,
        width: m.width,
        height: m.height,
      }))
      globalPrefs.value.batchMode = true
      globalPrefs.value.batchField = config.field === 'input_videos' ? 'input_videos' : 'input_images'
      if (config.field === 'input_videos') {
        globalPrefs.value.inputVideos = items
        globalPrefs.value.inputImages = []
      } else {
        globalPrefs.value.inputImages = items
        globalPrefs.value.inputVideos = []
      }
      const restQuery = { ...route.query }
      delete restQuery.loadInput
      router.replace({ query: restQuery })
      return
    }

    // Apply input based on what the tool's parameter_schema expects (keyed by
    // paramKey — the schema property/globalPrefs array — not accept type; a
    // video-only filter still restores into inputImages via input_images).
    if (mediaInputConfig.value?.paramKey === 'input_images' && config.inputImages?.length > 0) {
      const newImages = config.inputImages.map((img: any) => ({
        path: img.path,
        filename: img.filename || img.hash,
        hash: img.hash,
        mediaId: img.mediaId,
        width: img.width,
        height: img.height,
        // Preserve set fields for batch processing
        isSet: img.isSet,
        setItemCount: img.setItemCount,
        setId: img.setId
      }))
      // Untargeted sends (sidebar drop, send-to-tool) replace by default —
      // "this is the input now". Add keeps what's there and drops overflow
      // past the slot's capacity; a slot target swaps just that one item and
      // leaves the others (and their prep) as they are.
      globalPrefs.value.inputImages = mergeSlotItems(globalPrefs.value.inputImages, newImages, {
        append: config.append,
        replaceIndex: config.replaceIndex,
        max: mediaInputConfig.value.max,
      })
    }

    if (hasVideoFrames.value && config.startImage) {
      const newFrame = {
        path: config.startImage.path,
        filename: config.startImage.filename || config.startImage.hash,
        hash: config.startImage.hash,
        mediaId: config.startImage.mediaId,
        // Carry dimensions so the output-size footer and resolution auto-match
        // work — the send-to-tool / drag payload includes them.
        width: config.startImage.width,
        height: config.startImage.height,
      }
      if (config.replaceIndex === 0 || config.replaceIndex === 1) {
        // Slot target: 0 is the start frame, 1 the end frame; the other stays.
        if (config.replaceIndex === 0 || !videoImages.startImage) videoImages.startImage = newFrame
        else videoImages.endImage = newFrame
      } else if (config.append) {
        // Add intent: fill the first empty frame slot; if both are filled,
        // replace the end frame (the "appended" position).
        if (!videoImages.startImage) {
          videoImages.startImage = newFrame
        } else {
          videoImages.endImage = newFrame
        }
      } else {
        // Replace intent: this image IS the animation source. A leftover end
        // frame would be stale relative to the new start, so clear it too.
        videoImages.startImage = newFrame
        videoImages.endImage = null
      }
    }

    if (config.inputVideos?.length > 0) {
      const newVideos = config.inputVideos.map((vid: any) => ({
        path: vid.path,
        filename: vid.filename || vid.hash,
        hash: vid.hash,
        mediaId: vid.mediaId,
        width: vid.width,
        height: vid.height
      }))
      // Clamp to the video slot's declared capacity (x-max-items) so no entry
      // point can over-stuff a single-video tool — MediaPicker renders whatever
      // it is handed and only gates additions made through the picker itself.
      const videoMax = mediaInputConfig.value?.paramKey === 'input_videos'
        ? mediaInputConfig.value.max
        : Infinity
      // Same replace / add / slot-target policy as the image path above.
      globalPrefs.value.inputVideos = mergeSlotItems(globalPrefs.value.inputVideos, newVideos, {
        append: config.append,
        replaceIndex: config.replaceIndex,
        max: videoMax,
      })
    }

    // Audio handoff (send-to-tool of an audio asset → audio-conditioned tools)
    if (config.inputAudios?.length > 0) {
      const newAudios = config.inputAudios.map((aud: any) => ({
        path: aud.path,
        filename: aud.filename || aud.hash,
        hash: aud.hash,
        mediaId: aud.mediaId,
      }))
      globalPrefs.value.inputAudios = mergeSlotItems(globalPrefs.value.inputAudios, newAudios, {
        append: config.append,
        replaceIndex: config.replaceIndex,
        max: audioInputConfig.value?.max ?? 1,
      })
    }

    // Clear only the loadInput trigger; preserve project_id (and any other
    // params) so the KeepAlive component key stays on the project-scoped
    // instance instead of bouncing to the global tool.
    const restQuery = { ...route.query }
    delete restQuery.loadInput
    router.replace({ query: restQuery })
  } catch (err) {
    console.error('Failed to load pending input:', err)
    sessionStorage.removeItem(storageKey)
  }
}

// Shared function to apply a parsed GenerationConfigUpdate to the UI state.
// Used by both loadPendingGeneration() and loadRemix().
function applyAdaptedConfig(update: GenerationConfigUpdate): string {
  const applied: string[] = []

  // Apply prompt and prompt options
  if (update.prompt !== undefined) {
    globalPrefs.value.prompt = update.prompt
    applied.push('prompt')
  }
  if (update.negative_prompt !== undefined) {
    modelParams.value.negative_prompt = update.negative_prompt
  }
  if (update.promptOptions?.autoImprove) {
    globalPrefs.value.promptOptions = {
      ...globalPrefs.value.promptOptions,
      autoImprove: update.promptOptions.autoImprove
    }
  }
  // The way the source was made with (Fluent, Direct, Raw), when it recorded one.
  if (update.promptOptions?.way) {
    globalPrefs.value.promptOptions = {
      ...globalPrefs.value.promptOptions,
      ...wayOptions(update.promptOptions.way),
    }
  }

  // Apply LoRAs - merge with existing, never remove from UI list
  if (update.disableAllLoras) {
    toolLoras.value = toolLoras.value.map(l => ({ ...l, enabled: false }))
  } else if (update.loras && update.loras.length > 0) {
    const newLoraMap = new Map(update.loras.map(l => [l.lora, l]))
    const processedPaths = new Set<string>()

    const updatedExisting = toolLoras.value.map(existing => {
      const newConfig = newLoraMap.get(existing.lora)
      if (newConfig) {
        processedPaths.add(existing.lora)
        return { ...existing, weight: newConfig.weight, enabled: true }
      }
      return { ...existing, enabled: false }
    })

    const brandNewLoras: LoraPoolItem[] = update.loras
      .filter(l => !processedPaths.has(l.lora))
      .map(l => ({ lora: l.lora, weight: l.weight, enabled: true }))

    toolLoras.value = [...updatedExisting, ...brandNewLoras]
    applied.push(`${update.loras.length} LoRA${update.loras.length > 1 ? 's' : ''}`)
  } else {
    toolLoras.value = toolLoras.value.map(l => ({ ...l, enabled: false }))
  }

  // Apply model parameters
  const paramKeys = Object.keys(update.modelParams)
  for (const [key, value] of Object.entries(update.modelParams)) {
    (modelParams.value as any)[key] = value
  }
  // Output size: a hop carries its shape; explicit width/height (remix,
  // "more like this") become the fixed values. Either way the policy is
  // re-resolved against whatever input lands next.
  if (update.sizePolicy) {
    resolutionPolicy.value = applyCarriedPolicy(resolutionPolicy.value, update.sizePolicy, !isFromScratch.value)
  } else if (typeof update.modelParams.width === 'number' && typeof update.modelParams.height === 'number') {
    resolutionPolicy.value = policyWithDims(resolutionPolicy.value, update.modelParams.width, update.modelParams.height)
  }
  if (paramKeys.length > 0) {
    // Check if only dimension params were applied vs sampling params too
    const samplingParams = paramKeys.filter(k => !['width', 'height'].includes(k))
    if (samplingParams.length > 0) {
      applied.push('sampling params')
    }
  }

  // Apply the recorded post-processing chain — same non-destructive merge
  // philosophy as LoRAs: recorded steps are enabled/configured/added, extra
  // on-screen steps are disabled (kept), active steps take the recorded order.
  if (update.postProcessingChain && update.postProcessingChain.length > 0) {
    toolChain.value = mergeRecordedChain(toolChain.value, update.postProcessingChain)
    applied.push(`${update.postProcessingChain.length}-step chain`)
  }

  // Apply source inputs — clear if not provided so stale images don't carry over
  if (update.videoImages) {
    videoImages.startImage = update.videoImages.startImage || null
    videoImages.endImage = update.videoImages.endImage || null
  } else {
    videoImages.startImage = null
    videoImages.endImage = null
  }
  if (update.inputImages) {
    globalPrefs.value.inputImages = update.inputImages
  } else {
    globalPrefs.value.inputImages = []
  }

  // Seed is not applied here — it's tracked in remixSource for the "Use Seed" button.
  // The user's current randomizeSeed setting is preserved.

  // Build summary
  const carriedOver = applied.length > 0 ? applied.join(', ') : 'dimensions'
  const resetParts: string[] = []
  const samplingWasReset = Object.keys(update.modelParams).filter(k => !['width', 'height'].includes(k)).length === 0
  if (samplingWasReset) resetParts.push('sampling params reset to defaults')
  const resetStr = resetParts.length > 0 ? `. ${resetParts.join(', ')}` : ''
  return `Carried over: ${carriedOver}${resetStr}.`
}

// Load pending generation config from sessionStorage (used for "generate more like this" and "go to tool")
async function loadPendingGeneration() {
  // Nothing to land and nothing held: an ordinary load, which resolves on its own.
  if (startupHold == null && (pendingGenerationApplied.value || !route.query.loadGeneration)) return
  // This handoff's own hold on the elements' resolving, released when it's done (or has nothing to do).
  const hold = toolElements.holdForHandoff()
  if (startupHold != null) { toolElements.endRestore(startupHold); startupHold = null }
  let storageKey = ''
  try {
    if (pendingGenerationApplied.value) return
    if (!route.query.loadGeneration || !tool.value) return

    storageKey = makeToolDbKey(scopedToolId(tool.value.full_tool_id), 'pending_generation')
    const pendingConfig = sessionStorage.getItem(storageKey)
    if (!pendingConfig) return

    pendingGenerationApplied.value = true

    const data = JSON.parse(pendingConfig)
    sessionStorage.removeItem(storageKey)
    // A recorded run's elements ("Use these settings") get their images and LoRAs back;
    // a hop's elements arrive as they were on the other tool.
    if (!data._elements_state && Array.isArray(data.elements)) {
      const split = withoutElementInputs(data.source_inputs || [], data.loras || [], data.elements)
      data.source_inputs = split.sourceInputs
      data.loras = split.loras
    }
    const pendingMaskKey = makeToolDbKey(scopedToolId(tool.value.full_tool_id), 'pending_generation_mask')
    const hoppedMask = data._hasMask
      ? await getBlob<{ mask: string; format: typeof maskFormat.value }>(pendingMaskKey).catch(() => null)
      : null
    if (data._hasMask) {
      await deleteBlob(pendingMaskKey).catch(() => { /* best-effort handoff cleanup */ })
    }

    // Parse config into structured updates
    const update = parseGenerationConfig(data, {
      hasPrompt: hasPrompt.value,
      hasFrameCount: hasFrameCount.value,
      hasDuration: hasDuration.value,
      hasResolution: hasResolution.value,
      hasVideoFrames: hasVideoFrames.value,
      paramNames: Object.keys(parameterSchema.value?.properties || {}),
    })
    if (!update) return

    toolElements.beginRestore()
    applyAdaptedConfig(update)
    restoreKeyframes(data)

    // "Use these settings" from a lineage step is exact reproduction: the
    // recorded seed comes along and is locked, so Run makes the same image.
    // (Hops and "more like this" leave seed handling to the remix banner.)
    const preservedSeed = data.preserve_seed && data.seed != null && data.seed !== '' ? Number(data.seed) : NaN
    if (Number.isFinite(preservedSeed)) {
      modelParams.value.seed = preservedSeed
      modelParams.value.randomizeSeed = false
    }

    // Restore source inputs (reference images) from the hop. The input watcher
    // re-resolves the size.
    const sourceInputs: any[] = data.source_inputs || []
    if (update.sizePolicy && sourceInputs.length === 0) applyResolutionPolicy()
    if (sourceInputs.length > 0) {
      if (hasVideoFrames.value) {
        // I2V tools: restore start/end frames
        for (const source of sourceInputs) {
          if (!source.file_path) continue
          const refImage = inputItemFromSource(source)
          if (source.role === 'end_image') {
            videoImages.endImage = refImage
          } else {
            videoImages.startImage = refImage
          }
        }
      } else if (mediaInputConfig.value) {
        // Image tools: restore input images
        const restored: any[] = []
        for (const source of sourceInputs) {
          if (!source.file_path) continue
          restored.push({
            ...inputItemFromSource(source),
            _preprocessor: source.preprocessor || null,
            _preprocessorParams: source.preprocessor_params || null,
            _paintLayerPath: source.paint_layer || null,
            _extendPadding: source.extend_padding || null,
            _extendBgColor: source.extend_bg_color || null,
            _scale: source.scale || null,
            _flip: source.flip || null,
            _crop: source.crop || null,
          })
        }
        if (restored.length > 0) {
          if (hoppedMask && hasMask.value) {
            try {
              const transferredMask = await convertMaskDataUrl(
                hoppedMask.mask,
                hoppedMask.format,
                maskFormat.value,
              )
              const imagePath = restored[0].path
              const key = maskStorageKey.value
              if (key) await putBlob(key, { mask: transferredMask, imagePath })
              pendingHoppedMask = { mask: transferredMask, imagePath }
              hadMaskInSession.value = true
              maskDataUrl.value = transferredMask
            } catch (err) {
              console.warn('Failed to restore mask from tool hop:', err)
            }
          }
          globalPrefs.value.inputImages = restored
        }
      }
    }

    // The elements last, after the incoming LoRA list and images: elements that stay keep
    // their rows as this tool had them, and they pick once, for the shot as it now stands.
    const incomingLoras = (update.loras || []).map((l: any) => l.lora)
    if (data._elements_state) toolElements.restoreCarried(data._elements_state, incomingLoras)
    else toolElements.restoreLineage(data.elements, incomingLoras)

    // Restore remix source if carried from a tool hop
    if (data._remixSource) {
      remixSource.value = data._remixSource
    }

    // Clear only the loadGeneration trigger; keep project_id so we stay on the
    // project-scoped KeepAlive instance.
    const restQuery = { ...route.query }
    delete restQuery.loadGeneration
    router.replace({ query: restQuery })
  } catch (err) {
    console.error('Failed to load pending generation config:', err)
    if (storageKey) sessionStorage.removeItem(storageKey)
  } finally {
    toolElements.endRestore(hold)
  }
}

// Apply a preset carried on the route (global search preset results navigate
// here with ?preset_id=). Consumes the query param like loadPendingGeneration.
async function loadPresetFromQuery() {
  const presetId = route.query.preset_id
  if (!presetId || !tool.value) return
  try {
    if (!agentPresets.value.length) await refreshAgentPresets()
    const preset = agentPresets.value.find((p: any) => String(p.id) === String(presetId))
    if (preset) {
      handlePresetSelect(preset)
      aiPromptEditorRef.value?.setPromptText?.(globalPrefs.value.prompt || '')
    }
  } catch (err) {
    console.error('Failed to apply preset from query:', err)
  } finally {
    const restQuery = { ...route.query }
    delete restQuery.preset_id
    router.replace({ query: restQuery })
  }
}

// Tool results are Asset projections. Trashing one removes that Asset from the
// result feed while preserving Media retained by chats or containers.
async function handleTrashMedia({ mediaId, assetId, permanent = false }: { mediaId: number, assetId?: number, permanent?: boolean }) {
  try {
    if (!assetId) throw new Error(`Generated Media ${mediaId} has no Asset identity`)
    // A result that became a version is part of its input's item: trashing it
    // removes that version (as an item of its own, so it can be restored) and
    // leaves the item and its other versions alone.
    const target = await resultTrashTarget(mediaId, assetId)
    if (target == null) return
    await trashAsset(target, permanent)
  } catch (err) {
    console.error('Failed to move to trash:', err)
    addToast('Failed to move Asset to Trash', 'error')
  }
}

function handleRemixMedia(mediaId: number) {
  void loadRemix(String(mediaId))
}

// Load generation config from a media item (remix flow)
//
// loadRemix can fire more than once for a single remix — both the loadTool init
// path and the route-query watcher trigger it — so it MUST be re-entrancy safe.
// We stamp each call with a sequence number and bail after every await if a newer
// call has started, so a stale invocation can't clobber the winner's state. We
// also resolve the source frames into reference images BEFORE mutating UI state,
// then apply config + assign the frames synchronously — otherwise applyAdaptedConfig
// clears the frame picker. Resolve all source input objects first, then apply
// them synchronously so an i2v remix never lands with an empty start frame.
let loadRemixSeq = 0
// The Remix in flight: a newer one cancels it and lets go of its hold at once.
let remixInFlight: { hold: number; abort: AbortController } | null = null
async function loadRemix(mediaId: string) {
  if (!tool.value) return
  // This Remix's own hold: a newer one (or a hop) keeps its own until it lands.
  const hold = toolElements.holdForHandoff()
  const abort = new AbortController()
  if (remixInFlight) {
    remixInFlight.abort.abort()
    toolElements.endRestore(remixInFlight.hold)
  }
  remixInFlight = { hold, abort }

  const mySeq = ++loadRemixSeq
  loadingGenerationConfig.value = true

  try {
    const response = await axios.post(
      `/api/generate/config-from-media/${mediaId}?target_tool_id=${tool.value.full_tool_id}`,
      undefined,
      { signal: abort.signal },
    )
    if (loadRemixSeq !== mySeq) return  // superseded by a newer remix
    const data = response.data
    // The image's elements get back the images and LoRAs they put on; the user's own stay the user's.
    if (Array.isArray(data.elements) && data.elements.length) {
      const split = withoutElementInputs(data.source_inputs || [], data.loras || [], data.elements)
      data.source_inputs = split.sourceInputs
      data.loras = split.loras
    }

    // Parse config into structured updates
    const update = parseGenerationConfig(data, {
      hasPrompt: hasPrompt.value,
      hasFrameCount: hasFrameCount.value,
      hasDuration: hasDuration.value,
      hasResolution: hasResolution.value,
      hasVideoFrames: hasVideoFrames.value,
    })
    if (!update) return

    // Resolve source inputs for the target tool BEFORE touching UI state:
    // - I2V tools: use the ORIGINAL source inputs (start/end frames from the generation)
    //   NOT the output video — you want to re-generate from the same start frame
    // - Image-edit tools: use the remix source image itself as the input
    //   (the user wants to re-edit that result, not its ancestors)
    const sourceInputs: any[] = data.source_inputs || []
    const restoreVideoFrames = hasVideoFrames.value
    let resolvedStart: any = null
    let resolvedEnd: any = null
    let resolvedInputs: typeof globalPrefs.value.inputImages | null = null

    if (restoreVideoFrames && sourceInputs.length > 0) {
      // I2V: restore original start/end frames
      for (const source of sourceInputs) {
        if (!source.file_path) continue
        const refImage = inputItemFromSource(source)
        if (source.role === 'end_image') {
          resolvedEnd = refImage
        } else {
          resolvedStart = refImage
        }
      }
    } else if (mediaInputConfig.value) {
      // For image-to-image tools: restore the original source inputs (reference images) if they exist.
      // If the source was t2i (no source inputs), don't populate inputImages — let the tool stay in t2i mode.
      const editSourceInputs = sourceInputs.filter((s: any) => s.role !== 'start_image' && s.role !== 'end_image')
      if (editSourceInputs.length > 0) {
        // Original was image-to-image: restore the original input images, not the output
        const restoredImages: typeof globalPrefs.value.inputImages = []
        for (const source of editSourceInputs) {
          if (!source.file_path) continue
          restoredImages.push({
            ...inputItemFromSource(source),
            _preprocessor: source.preprocessor || null,
            _preprocessorParams: source.preprocessor_params || null,
            _paintLayerPath: source.paint_layer || null,
            _extendPadding: source.extend_padding || null,
            _extendBgColor: source.extend_bg_color || null,
            _scale: source.scale || null,
            _flip: source.flip || null,
            _crop: source.crop || null,
          })
        }
        if (restoredImages.length > 0) {
          resolvedInputs = restoredImages
        }
      }
      // If no edit source inputs (t2i source), don't set inputImages — tool stays in t2i mode
    }

    // Everything below is synchronous: apply config (which clears frames/inputs)
    // then immediately reinstate the resolved source images, so the picker goes
    // straight from old → restored with no empty intermediate frame.
    if (loadRemixSeq !== mySeq) return
    startAgentConversationOver()
    toolElements.beginRestore()
    applyAdaptedConfig(update)
    if (restoreVideoFrames) {
      videoImages.startImage = resolvedStart
      videoImages.endImage = resolvedEnd
    } else if (resolvedInputs) {
      globalPrefs.value.inputImages = resolvedInputs
    }
    // After the incoming LoRA list and images: one resolution for the shot as it now stands.
    toolElements.restoreLineage(data.elements, (update.loras || []).map((l: any) => l.lora))

    // Set remix source
    remixSource.value = {
      mediaId: Number(mediaId),
      promptSnippet: data.source_prompt_snippet || '',
      renderedPrompt: data.prompt_variants?.rendered || undefined,
      seed: data.seed ?? null,
      promptMetadata: data.prompt_metadata || undefined,
    }

    // Clear only the remix trigger params; keep project_id so we stay on the
    // project-scoped KeepAlive instance.
    const restQuery = { ...route.query }
    delete restQuery.remixFrom
    delete restQuery.inspireFrom
    delete restQuery.loadFromMedia
    router.replace({ query: restQuery })
  } catch (err) {
    if (!axios.isCancel(err)) console.error('Failed to load remix from media:', err)
  } finally {
    if (remixInFlight?.hold === hold) remixInFlight = null
    toolElements.endRestore(hold)
    if (loadRemixSeq === mySeq) loadingGenerationConfig.value = false
  }
}

// Handle hopping to another tool with current state
async function handleHopToTool(targetTool: { full_tool_id: string; name: string }, targetTab?: { projectId?: number | null; instanceId?: string }) {
  if (!tool.value) return

  trackTelemetry('tool_hop_used', {
    _fromToolId: tool.value.full_tool_id,
    _toToolId: targetTool.full_tool_id,
  }, 'generation')

  loadingGenerationConfig.value = true

  try {
    // Extract current state for transfer. The LoRA rows the elements added stay behind: the
    // elements travel and add their own on arrival, if they fit the target's model.
    const elementLoras = toolElements.ownedLoraPaths()
    const currentLoras = toolLoras.value.filter(l => !elementLoras.has(l.lora)).map(l => ({
      lora: l.lora,
      weight: l.weight,
      enabled: l.enabled
    }))
    const currentMask = maskDataUrl.value
    const currentMaskFormat = maskFormat.value

    // Collect input images: regular input images + inpaint refs + video frames
    const allInputImages: any[] = [
      ...(globalPrefs.value.inputImages || []),
      ...(globalPrefs.value.inpaintRefImages || []),
    ]
    if (videoImages.startImage) {
      allInputImages.push({ ...videoImages.startImage, role: 'start_image' })
    }
    if (videoImages.endImage) {
      allInputImages.push({ ...videoImages.endImage, role: 'end_image' })
    }

    // Call backend to exact-match loras to target tool
    const response = await axios.post('/api/generate/config-for-tool-hop', {
      target_tool_id: targetTool.full_tool_id,
      prompt: globalPrefs.value.prompt || '',
      negative_prompt: modelParams.value.negative_prompt || '',
      input_images: allInputImages,
      current_loras: currentLoras,
      duration: hasDuration.value ? modelParams.value.duration : undefined,
    })

    const hopConfig = response.data

    // Store config in sessionStorage for the target tool to pick up.
    // An explicitly picked instance tab wins; otherwise target the
    // most-recent open instance of the target tool in THIS view's project
    // scope (hop previously dropped project scope). Key is instance-scoped.
    const { resolveToolInstance } = _tabsForFeed
    const hopProjectId = targetTab ? (targetTab.projectId ?? null) : ownProjectScopeId
    const hopInstanceId = targetTab?.instanceId
      ?? resolveToolInstance(targetTool.full_tool_id, hopProjectId).instanceId
    const targetScopedId = toolInstanceScopedId(targetTool.full_tool_id, hopProjectId, hopInstanceId)
    const storageKey = makeToolDbKey(targetScopedId, 'pending_generation')
    const payload: Record<string, any> = {
      prompt: hopConfig.prompt,
      negative_prompt: hopConfig.negative_prompt,
      loras: hopConfig.matched_loras,
      ...(hopConfig.duration !== undefined ? { duration: hopConfig.duration } : {}),
      // Carry the ORIGINAL (pre-prep) path plus all non-destructive prep settings
      // so the target tool re-applies them rather than baking onto an already-prepped image.
      source_inputs: (hopConfig.input_images || []).map((img: any) => ({
        file_path: img._originalPath || img.path || img.file_path,
        media_id: img.mediaId ?? img.media_id,
        preprocessor: img._preprocessor || img.preprocessor || null,
        preprocessor_params: img._preprocessorParams || img.preprocessor_params || null,
        paint_layer: img._paintLayerPath || img.paint_layer || null,
        extend_padding: img._extendPadding || img.extend_padding || null,
        extend_bg_color: img._extendBgColor || img.extend_bg_color || null,
        scale: img._scale || img.scale || null,
        flip: img._flip || img.flip || null,
        crop: img._crop || img.crop || null,
        role: img.role || null,
      })),
      // Shape travels with the work; size stays with the target tool.
      ...((hasWidthHeight.value || allowedDimensions.value)
        ? { size_policy: { ...carriedPolicy(resolutionPolicy.value, resolveResolution(resolutionPolicy.value, drivingImage.value, parameterSchema.value?.properties, resolveOptions.value)), from: tool.value.name } }
        : {}),
      // Don't transfer sampling params - let target tool use its defaults.
      // Params that describe the work (outpaint expand edges) carry by name.
      carried_params: hopCarriedParams(Object.keys(parameterSchema.value?.properties || {}), modelParams.value),
    }

    // Carry forward inspiration source if set
    if (remixSource.value) {
      payload._remixSource = remixSource.value
    }

    // The attached elements and the user's checks travel separately from the user's images.
    const carriedElements = toolElements.carried()
    if (carriedElements) payload._elements_state = carriedElements

    // Masks are too large for sessionStorage. Stage them in IndexedDB beside
    // the pending handoff, then bind them to the target's copied image path
    // when that ToolView consumes the hop.
    const pendingMaskKey = makeToolDbKey(targetScopedId, 'pending_generation_mask')
    if (currentMask && inpaintSourceImage.value?.path) {
      await putBlob(pendingMaskKey, { mask: currentMask, format: currentMaskFormat })
      payload._hasMask = true
    } else {
      await deleteBlob(pendingMaskKey).catch(() => { /* clear a superseded handoff */ })
    }

    sessionStorage.setItem(storageKey, JSON.stringify(payload))

    // Navigate to target tool instance
    router.push(toolInstanceRoute(targetTool.full_tool_id, hopProjectId, hopInstanceId, {
      loadGeneration: Date.now().toString(),  // Force detection for KeepAlive'd components
    }))
  } catch (err) {
    console.error('Failed to hop to tool:', err)
  } finally {
    loadingGenerationConfig.value = false
  }
}

// Job submission
// Run click: queue `batchSize` generations back-to-back. A batch is just the
// shortcut to pressing Run N times — no grouping. Each iteration captures the
// current seed and (when randomize is on) rolls a fresh one for the next, so a
// batch yields N distinct seeds exactly as repeated clicks would.
type ForeverSubmitOptions = {
  foreverBackendName?: string
  foreverSessionId?: number
  foreverReserved?: boolean
  foreverReservationId?: string
  // One-off count for THIS run only (the agent's generate(count)). Overrides the
  // persistent batchSize for this submit without mutating it. Ignored in forever mode.
  countOverride?: number
  // Prompt programs: replay these draws exactly (same choices, new seed).
  programFixed?: Record<string, any>
  programDrawSeed?: number
  // This job's tile, opened when the run was clicked (submitJob).
  runTile?: RunTile
}

/** A run's placeholder in the strip from the click until its job is queued, with the
    sidebar's spinner. `close` is safe to call twice. */
type RunTile = { id: string; close: () => void; fail: (error: string) => void }
function openRunTile(label: string | null, prompt: string = globalPrefs.value.prompt,
  size: { width?: any; height?: any } = modelParams.value): RunTile {
  const id = jobsManager.addPendingJob(prompt, {
    model_name: tool.value!.model,
    generator_name: tool.value!.generator,
    // The requested resolution, so the tile is already the shape of the result.
    width: size.width,
    height: size.height,
  }, label)
  const finish = beginInstanceWork(generatorInstanceId)
  let open = true
  return {
    id,
    close: () => {
      if (!open) return
      open = false
      stagedTiles.delete(id)
      jobsManager.removePendingJob(id)
      finish()
    },
    // The submit failed before a job was queued: the tile stays as a failed tile.
    fail: (error: string) => {
      if (!open) return
      open = false
      stagedTiles.delete(id)
      if (!jobsManager.failPendingJob(id, error)) jobsManager.removePendingJob(id)
      finish()
    },
  }
}

// Tiles that follow their prompt's steps: the editor's guess at the click, then the server's
// word as each step starts (generation_prompt_stage, backend prompt_stage.py).
const stagedTiles = new Set<string>()
function setTileStage(tile: RunTile, stage: PromptStage) {
  stagedTiles.add(tile.id)
  if (!jobsManager.setPendingJobStage(tile.id, stageTile(stage))) stagedTiles.delete(tile.id)
}
function handlePromptStage(data: any) {
  const id = data?.client_ref
  if (!id || !stagedTiles.has(id) || (data.stage !== 'picking' && data.stage !== 'writing')) return
  if (!jobsManager.setPendingJobStage(id, stageTile(data.stage))) stagedTiles.delete(id)
}

type SubmitJobResult = {
  submitted: boolean
  declineReservation: boolean
  stopRun?: boolean
}

function isForeverSubmissionCurrent(options: ForeverSubmitOptions): boolean {
  return isSubmissionCurrent({
    unmounted: toolViewUnmounted,
    tabClosed: ownTabClosed.value,
    currentProfileId: getCurrentProfileId(),
    ownerProfileId: promptAgentProfileId,
    foreverSessionId: options.foreverSessionId,
    activeForeverMode: uiState.value.generateForeverMode,
    activeForeverSessionId: foreverModeSessionId.value,
  })
}

function noSubmit(options: ForeverSubmitOptions, declineReservation = true): SubmitJobResult {
  return {
    submitted: false,
    declineReservation: declineReservation && options.foreverReserved !== false,
  }
}

/** {{names}} in the prompt that aren't saved wildcards or segments. */
const { wildcards: savedWildcards } = useWildcards()
const { segments: savedSegments } = useSegments()
function unknownSmartNames(prompt: string): string[] {
  const known = new Set([...savedWildcards.value.map(w => w.name.toLowerCase()), ...savedSegments.value.map(s => s.name.toLowerCase())])
  const lines = prompt.split('\n').filter(l => !l.trimStart().startsWith('#'))
  const names = [...lines.join('\n').matchAll(/\{\{([^{}]+)\}\}/g)].map(m => m[1].trim())
  return [...new Set(names.filter(n => n && !known.has(n.toLowerCase())))]
}

/** Inputs holding a picture that was just edited move on to the edited one. */
let landedSaves: EditorSave[] = []
let following: Promise<void> | null = null

/** Without a save: finish following the ones that landed. */
function followSavedEdits(save?: EditorSave): Promise<void> {
  // The same save is heard from this window's editor and from the server.
  if (save && !landedSaves.some(s => s.previousMediaId === save.previousMediaId && s.mediaId === save.mediaId)) {
    landedSaves.push(save)
  }
  if (!landedSaves.length) return Promise.resolve()
  following ??= (async () => {
    try {
      for (let seen = 0; seen < landedSaves.length;) {
        seen = landedSaves.length
        try {
          await moveInputs(landedSaves)
        } catch (err) {
          // Another save landed meanwhile: that picture replaced the one asked for.
          if (seen === landedSaves.length) throw err
        }
      }
      landedSaves = []
    } finally {
      // After a failure the saves are kept, for the next Run to try again.
      following = null
    }
  })()
  return following
}

function onSavedEdit(save: EditorSave) {
  followSavedEdits(save).catch(err => console.warn('[ToolView] could not load an edited input:', err))
}

async function moveInputs(saves: EditorSave[]) {
  const prefs = globalPrefs.value
  // A mask was drawn on the first picture as it is.
  const inputs = await followEditorSaves(() => prefs.inputImages || [], saves, getMediaItem,
    index => index === 0 && !!maskDataUrl.value)
  if (inputs) prefs.inputImages = inputs
  const references = await followEditorSaves(() => prefs.inpaintRefImages || [], saves, getMediaItem)
  if (references) prefs.inpaintRefImages = references
  const frames = await followEditorSaves(() => frameItems.value, saves, getMediaItem)
  if (frames) updateFrameItems(frames)
}

/** Save what open editors still hold of this run's inputs, so it runs on the edited pictures. */
async function savePendingInputEdits() {
  if (hasPendingEditorSaves()) {
    const inputs = [...(globalPrefs.value.inputImages || []), ...(globalPrefs.value.inpaintRefImages || []), ...frameItems.value]
    const mediaIds = inputs.map((item: any) => item?.mediaId).filter(Boolean)
    const assetIds = await Promise.all(mediaIds.map(id =>
      getMediaItem(id).then((media: any) => media?.asset_id).catch((err: any) => {
        // Gone from the library, so no editor has it open.
        if (err?.response?.status === 404) return null
        throw err
      })))
    await settleEditorEdits(assetIds)
  }
  await followSavedEdits()
  await saveAsVersion.targetSettled()
}

async function submitJob(options: ForeverSubmitOptions = {}): Promise<SubmitJobResult> {
  if (!tool.value || !canSubmit.value) return noSubmit(options)
  if (!isForeverSubmissionCurrent(options)) return noSubmit(options, false)

  try {
    await savePendingInputEdits()
  } catch (err) {
    console.error('[ToolView] could not save edits before the run:', err)
    submissionError.value = 'Your edits to this image couldn’t be saved, so nothing ran. Try again.'
    addToast(submissionError.value, 'error')
    return noSubmit(options)
  }
  if (!isForeverSubmissionCurrent(options)) return noSubmit(options, false)

  // A dropped video becomes an image only after an async frame grab. If the user
  // hits Run before that settles, wait for it (and one more pass in case a drop
  // landed mid-flight) so we never submit a raw video to an image tool.
  await normalizeVideoInputsToFrames()
  await normalizeVideoInputsToFrames()
  if (hasPendingVideoInput()) {
    submissionError.value = "Couldn't turn the dropped video into a frame — remove it and try again."
    addToast(submissionError.value, 'error')
    return noSubmit(options)
  }
  if (!isForeverSubmissionCurrent(options)) return noSubmit(options, false)

  // A {{name}} is a saved wildcard or prompt segment, in every way but Raw; one that isn't
  // saved can't be filled. Never send it through as literal text.
  const unfillable = !rawMode.value && hasPrompt.value
    ? unknownSmartNames(globalPrefs.value.prompt || '') : []
  // It's a mistake in the prompt, so the editor marks it (like a syntax error) and the
  // run waits; one quiet line says why, no toast.
  if (unfillable.length) {
    submissionError.value = `{{${unfillable[0]}}} isn’t a saved wildcard, so nothing ran.`
    return noSubmit(options)
  }

  const count = options.foreverBackendName || versioningNow.value
    ? 1
    : Math.min(8, Math.max(1, options.countOverride ?? uiState.value.batchSize ?? 1))
  // A Fluent run's tiles go up now, one per image, saying which prompt step each is on until
  // its job is queued: its details picked (slots and lists drawn and checked to fit
  // together), then its prompt written by the chat model. A run never waits for the prompt
  // to be read: a slot not read yet goes in as its words. submitOneJob settles each tile's
  // first step once its prompt options are known, and hands the tile to its job.
  promptProgram.ensureReady()
  const varies = promptVaries(promptProgram.status.value, promptProgram.program.value)
  const tiles: RunTile[] = promptProgram.status.value !== 'off'
    ? Array.from({ length: count }, () => {
      const t = openRunTile(null)
      setTileStage(t, firstStage({ varies, writes: true }))
      return t
    })
    : []
  const closeTiles = () => tiles.forEach(t => t.close())

  let submitted = false
  let declineReservation = noSubmit(options).declineReservation
  for (let i = 0; i < count; i++) {
    if (!isForeverSubmissionCurrent(options)) {
      closeTiles()
      break
    }
    const tile = tiles[i]
    // This image's tile was cancelled while the prompt was read: it isn't made.
    if (tile && jobsManager.wasPendingJobCancelled(tile.id)) {
      tile.close()
      continue
    }
    let result: SubmitJobResult
    try {
      result = await submitOneJob({ ...options, runTile: tile })
    } catch (e) {
      closeTiles()
      throw e
    }
    if (!result.submitted) tile?.close()
    submitted = result.submitted || submitted
    declineReservation = result.declineReservation
    if (result.stopRun) {
      for (const remaining of tiles.slice(i + 1)) remaining.close()
      break
    }
  }
  return { submitted, declineReservation }
}

function recordUnsubmittedForeverWork(options: ForeverSubmitOptions) {
  if (!isForeverSubmissionCurrent(options)) return
  if (options.foreverBackendName && options.foreverReserved !== false) {
    declineWorkRequest(options.foreverBackendName, options.foreverReservationId)
  }
  void recordForeverFailure()
}

async function submitOneJob(options: ForeverSubmitOptions = {}): Promise<SubmitJobResult> {
  let runTile = options.runTile
  const tileCancelled = () => !!runTile && jobsManager.wasPendingJobCancelled(runTile.id)
  const shouldSubmit = () => !tileCancelled() && isForeverSubmissionCurrent(options)
  if (!tool.value || !canSubmit.value) {
    return noSubmit(options)
  }
  if (!shouldSubmit()) return noSubmit(options, tileCancelled())

  submissionError.value = null
  submissionErrorCode.value = null

  // Ensure seed exists
  if (!modelParams.value.seed) {
    modelParams.value.seed = generateRandomSeed()
  }

  const builderConfig: PayloadBuilderConfig = {
    tool: tool.value as any,
    generatorInstanceId,
    autoDeleteDuration: autoDeleteDuration.value,
    projectId: projectScopeId.value,
  }
  // The result becomes this item's next version (see versioningNow), as long as
  // that item is still the input once the submit's preparation is done.
  const versionFor = versioningNow.value && !options.foreverBackendName ? versionTarget.value : null
  const versionAssetId = () =>
    versionFor && versionInputMediaId.value === versionFor.mediaId ? versionFor.assetId : null

  // Execute pre-upload tasks (e.g., mask upload for inpaint)
  const uploadResults: Record<string, any> = {}
  const mask = maskDataUrl.value
  const maskTarget = globalPrefs.value.inputImages?.[0]?.path
  const preUploadTasks = getPreUploadTasks(builderConfig, {
    globalPrefs: globalPrefs.value as PayloadBuilderState['globalPrefs'],
    maskDataUrl: mask,
  })

  for (const task of preUploadTasks) {
    if (!shouldSubmit()) return noSubmit(options, tileCancelled())
    try {
      Object.assign(uploadResults, await task())
    } catch (err: any) {
      if (!shouldSubmit()) return noSubmit(options, tileCancelled())
      console.error('Pre-upload task failed:', err)
      submissionError.value = err.response?.data?.detail || 'Upload failed'
      return noSubmit(options)
    }
  }
  if (!shouldSubmit()) return noSubmit(options, tileCancelled())

  // An Element can be detached while a paint layer uploads. Resolve after uploads
  // and capture its images, LoRAs and writer instructions without another await.
  await toolElements.ensureResolved()
  if (!shouldSubmit()) return noSubmit(options, tileCancelled())
  if (mask !== maskDataUrl.value || (mask && maskTarget !== globalPrefs.value.inputImages?.[0]?.path)) {
    addToast('The mask or its image changed. Run again to use the updated mask.', 'warning')
    return { ...noSubmit(options), stopRun: true }
  }
  // The fresh plan may have taken away images the run needed (an element's only pick).
  if (!canSubmit.value || (elementRefsAllowed() && !globalPrefs.value.batchMode
    && (tool.value.parameter_schema?.required || []).includes('input_images') && !hasVideoFrames.value
    && !inputImagesSatisfied((globalPrefs.value.inputImages?.length ?? 0) + toolElements.elementImages().length))) {
    return noSubmit(options)
  }

  // Build state for payload builder. The elements' checked images go after the user's.
  const builderState: PayloadBuilderState = {
    globalPrefs: globalPrefs.value as any,
    modelParams: modelParams.value,
    videoImages,
    maskDataUrl: maskDataUrl.value,
    elementImages: elementRefsAllowed() ? toolElements.elementImages() as PayloadBuilderState['elementImages'] : [],
    enabledLoras: getToolEnabledLoras(),
    inputImageWidth: inputImageWidth.value,
    inputImageHeight: inputImageHeight.value,
    finalResolution: finalResolution.value,
    // When the size follows the first image's shape, that image is the frame.
    sizeFrame: resolutionPolicy.value.followShape && !!drivingImage.value && !outputsVideo.value,
  }

  // Build captured state from schema
  const capturedState = buildCapturedState(builderConfig, builderState, uploadResults)

  // Thread inspiration lineage into parameters
  if (remixSource.value) {
    capturedState.parameters.inspired_by_media_id = remixSource.value.mediaId
  }

  // Attach the post-processing chain (enabled steps, in run order). It rides
  // job parameters so it lands in generation_metadata.parameters and triggers
  // the chain executor when the base generation completes.
  if (toolChain.value.enabled) {
    const recordedSteps = toRecordedSteps(toolChain.value)
    if (recordedSteps.length > 0) {
      capturedState.parameters.post_processing_chain = recordedSteps
    }
  }

  // Randomize seed for next submission (after capturing current seed)
  if (modelParams.value.randomizeSeed) {
    modelParams.value.seed = generateRandomSeed()
  }

  // Build base payload
  const basePayload = buildBasePayload(builderConfig, builderState)

  // Check for prompt enhancement
  const toolHasPrompt = hasPromptFeature(builderConfig)
  const prompt = capturedState.parameters.prompt || ''
  // Enhance Prompt is family-aware: thread the tool's model + enhancement mode
  // into the generate-time pipeline. The backend picks the style from the model;
  // Ideogram (mode 'ideogram-json') runs as the post-resolve JSON step.
  // How the prompt goes (utils/fluentSubmit.ts): Raw untouched; Direct, or no chat model,
  // with no program; otherwise Fluent's program.
  const promptOptions = shapePromptOptions(capturedState.promptOptions, {
    llmUnconfigured: llmUnconfigured.value,
    toolHasPrompt,
    unsupported: promptProgram.unsupported.value,
    directDetail: enhanceMode.value !== 'ideogram-json',
    enhance: {
      model: toolModelString.value || null,
      // Task-authoritative: video tools always get cinematography.
      isVideo: enhanceIsVideo.value,
      // Task-authoritative: audio tools always get the sound-focused style.
      isAudio: enhanceIsAudio.value,
      // Input images on a non-video tool → edit-style enhancement.
      inputImageCount: enhanceInputImageCount.value,
      // Supplied soundtrack → the enhancer describes the picture, not the sound.
      audioConditioned: enhanceAudioConditioned.value,
      mode: enhanceMode.value,
      // i2v: source frame for the enhancer (used on the cinematography path).
      mediaId: enhanceSourceMediaId.value,
    },
    program: promptProgram.payload(options.programFixed, options.programDrawSeed),
    fluentScopeKey: promptAgentScopeKey,
  })
  const enhanceOn = !!promptOptions?.autoImprove?.enabled
  // What the elements tell the prompt writers, and which elements the output was made with.
  const elementContext = toolElements.elementContext(isIdeogram4.value)
  if (promptOptions && elementContext) promptOptions.elementContext = elementContext
  const jobElements = toolElements.jobElements(enhanceOn)
  if (jobElements) capturedState.parameters._elements = jobElements

  // Ideogram JSON needs the real canvas so the model composes layout/bboxes for
  // the right aspect ratio (Ideogram 4 uses fixed width×height presets).
  const imageSize = enhanceOn && enhanceMode.value === 'ideogram-json'
    ? { width: Number(capturedState.parameters?.width) || null, height: Number(capturedState.parameters?.height) || null }
    : undefined

  // Show a pending placeholder whenever the generate-time prompt pipeline may
  // do LLM work. Enhancement happens server-side at submit time (either from
  // the forever-mode warm pool or synchronously), so keep the slot visibly
  // active until the backend emits the real queued job.
  // A prompt program is already prepared by now; running it needs no LLM.
  const needsEnhancing = toolHasPrompt && (
    (enhanceOn && !promptOptions?.program) ||
    promptOptions?.translate?.enabled
  )
  // A Fluent run brought its tile from the click (submitJob). The submit names its tile
  // (client_ref), so the job it queues retires this tile and no other.
  if (!runTile && needsEnhancing) runTile = openRunTile(null, prompt, capturedState.parameters || {})
  // The tile says which step its prompt is on (Direct's too).
  if (runTile) {
    setTileStage(runTile, firstStage({
      varies: !!promptOptions?.program && promptVaries(promptProgram.status.value, promptProgram.program.value),
      writes: promptWrites(promptOptions),
    }))
  }
  const removePendingEnhancementJob = () => runTile?.close()
  // A submit that fails says so where the run was clicked: its tile turns into a failed
  // tile with the reason. A run without a tile gets a toast; the line under the controls
  // is too far down the panel to be seen.
  const showSubmitFailure = (err: any) => {
    // The user already cancelled this run: nothing to report.
    if (tileCancelled()) return removePendingEnhancementJob()
    const message = classifySubmissionError(err)
    submissionError.value = message
    if (runTile) runTile.fail(message)
    // Forever mode counts its own failures and says so.
    else if (options.foreverSessionId == null) addToast(message, 'error', 8000)
  }

  // Media-batch: run the tool once per item in the batched slot.
  if (globalPrefs.value.batchMode) {
    const batchField = globalPrefs.value.batchField || 'input_images'
    const mediaIds = mediaInputItems.value.map((i: any) => i.mediaId).filter(Boolean)
    if (mediaIds.length === 0) {
      submissionError.value = 'Batch slot has no library items to run'
      removePendingEnhancementJob()
      return noSubmit(options)
    }
    const trackForeverBatchSubmit = options.foreverSessionId != null && isForeverSubmissionCurrent(options)
    if (trackForeverBatchSubmit) foreverModeBatchSubmitInFlight.value = true
    const clearForeverBatchSubmit = () => {
      if (trackForeverBatchSubmit) foreverModeBatchSubmitInFlight.value = false
    }

    // Backend injects the batched media (and its prep) per item, so strip those
    // fields from the shared parameters.
    const batchParameters: Record<string, any> = { ...capturedState.parameters }
    const mediaIdField = batchField === 'input_videos' ? 'input_video_media_ids' : 'input_media_ids'
    for (const k of [batchField, mediaIdField, '_original_input_paths', '_original_input_hashes',
      '_input_preprocessors', '_input_preprocessor_params', '_input_paint_layers',
      '_input_extend_padding', '_input_extend_bg_colors', '_input_scales', '_input_flips',
      '_input_crops']) {
      delete batchParameters[k]
    }

    // Uniform batch-safe prep, read from the representative item (the prep the
    // user set on the collapsed stack tile). Backend applies it to every item.
    const rep: any = mediaInputItems.value[0] || {}
    const prep: Record<string, any> = {}
    if (rep._scale) prep.scale = rep._scale
    if (rep._flip) prep.flip = rep._flip
    if (rep._crop) prep.crop = rep._crop
    if (rep._preprocessor) {
      prep.preprocessor = rep._preprocessor
      prep.preprocessor_params = rep._preprocessorParams || null
    }
    if (rep._extendPadding) {
      prep.extend_padding = rep._extendPadding
      prep.extend_bg_color = rep._extendBgColor || null
    }

    const constantInputs = extractMediaBatchConstantInputs(batchParameters, batchField)

    submitMediaBatchJobAsync({
      prompt,
      promptOptions,
      imageSize,
      buildPayload: (processedPrompt, promptMetadata) => ({
        ...basePayload,
        prompt_options: promptOptions || undefined,
        forever_work_reserved: options.foreverReserved === true,
        forever_reservation_id: options.foreverReservationId,
        client_ref: runTile?.id,
        batch_input: { field: batchField, media_ids: mediaIds },
        constant_inputs: constantInputs,
        parameters: { ...batchParameters, ...(toolHasPrompt ? { prompt: processedPrompt } : {}) },
        prep: Object.keys(prep).length ? prep : undefined,
        prompt_metadata: promptMetadata,
      }),
      shouldSubmit,
      onCancelled: () => {
        removePendingEnhancementJob()
        clearForeverBatchSubmit()
      },
      onSubmitted: (batchInfo: BatchJobResponse) => {
        // By the ids the server just queued: their events may not have arrived yet.
        if (tileCancelled()) for (const id of batchInfo.job_ids || []) void jobsManager.cancelJob(id, { notifyOnError: false })
        removePendingEnhancementJob()
        console.log(`Media-batch submitted: ${batchInfo.total_jobs} jobs, batch_id: ${batchInfo.batch_id}`)
        if (uiState.value.generateForeverMode) {
          foreverModeActiveBatchId.value = batchInfo.batch_id
        }
        clearForeverBatchSubmit()
      },
      onError: (err: any) => {
        clearForeverBatchSubmit()
        showSubmitFailure(err)
      },
      onNoBackendSubmission: () => {
        clearForeverBatchSubmit()
        recordUnsubmittedForeverWork(options)
      },
      onBackendRejected: () => {
        clearForeverBatchSubmit()
        void recordForeverFailure()
      },
    })
    return { submitted: true, declineReservation: false }
  }

  // Check if this is a batch submission (any input has a set)
  const inputImages = globalPrefs.value.inputImages || []
  const hasSetInput = inputImages.some((img: any) => img.isSet)

  if (hasSetInput) {
    // Batch submission - convert set inputs to set_id format
    const setInput = inputImages.find((img: any) => img.isSet)
    if (!setInput?.setId) {
      console.error('Set input missing setId')
      submissionError.value = 'Invalid set input'
      removePendingEnhancementJob()
      return noSubmit(options)
    }
    const trackForeverBatchSubmit = options.foreverSessionId != null && isForeverSubmissionCurrent(options)
    if (trackForeverBatchSubmit) foreverModeBatchSubmitInFlight.value = true
    const clearForeverBatchSubmit = () => {
      if (trackForeverBatchSubmit) foreverModeBatchSubmitInFlight.value = false
    }

    // Build parameters with set reference for the first media input
    const batchParameters = { ...capturedState.parameters }

    // Find the input field name for images (could be input_image, input_images, etc.)
    const mediaInputFields = ['input_image', 'input_images', 'image', 'images', 'source_image']
    for (const field of mediaInputFields) {
      if (field in batchParameters) {
        batchParameters[field] = { set_id: setInput.setId }
        break
      }
    }

    // Submit batch job
    submitBatchJobAsync({
      prompt,
      promptOptions,
      imageSize,
      buildPayload: (processedPrompt, promptMetadata) => ({
        ...basePayload,
        prompt_options: promptOptions || undefined,
        forever_work_reserved: options.foreverReserved === true,
        forever_reservation_id: options.foreverReservationId,
        client_ref: runTile?.id,
        parameters: {
          ...batchParameters,
          ...(toolHasPrompt ? { prompt: processedPrompt } : {}),
        },
        prompt_metadata: promptMetadata,
        // Let backend generate smart title from input set info
      }),
      shouldSubmit,
      onCancelled: () => {
        removePendingEnhancementJob()
        clearForeverBatchSubmit()
      },
      onSubmitted: (batchInfo: BatchJobResponse) => {
        // By the ids the server just queued: their events may not have arrived yet.
        if (tileCancelled()) for (const id of batchInfo.job_ids || []) void jobsManager.cancelJob(id, { notifyOnError: false })
        removePendingEnhancementJob()
        console.log(`Batch submitted: ${batchInfo.total_jobs} jobs, batch_id: ${batchInfo.batch_id}`)
        // Track active batch for forever mode (batches run sequentially)
        if (uiState.value.generateForeverMode) {
          foreverModeActiveBatchId.value = batchInfo.batch_id
        }
        clearForeverBatchSubmit()
      },
      onError: (err: any) => {
        clearForeverBatchSubmit()
        showSubmitFailure(err)
      },
      onNoBackendSubmission: () => {
        clearForeverBatchSubmit()
        recordUnsubmittedForeverWork(options)
      },
      onBackendRejected: () => {
        clearForeverBatchSubmit()
        void recordForeverFailure()
      },
    })
  } else {
    // Regular single-job submission
    submitJobAsync({
      prompt,
      promptOptions,
      imageSize,
      buildPayload: (processedPrompt, promptMetadata) => ({
        ...basePayload,
        prompt_options: promptOptions || undefined,
        forever_work_reserved: options.foreverReserved === true,
        forever_reservation_id: options.foreverReservationId,
        client_ref: runTile?.id,
        parameters: {
          ...capturedState.parameters,
          ...(toolHasPrompt ? { prompt: processedPrompt } : {}),  // Override with processed prompt
        },
        prompt_metadata: promptMetadata,
        ...versionPayload(versionAssetId()),
      }),
      shouldSubmit,
      onCancelled: removePendingEnhancementJob,
      onSubmitted: (job) => {
        if (tileCancelled() && job?.job_id != null) void jobsManager.cancelJob(job.job_id)
        removePendingEnhancementJob()
      },
      onError: showSubmitFailure,
      onNoBackendSubmission: () => {
        recordUnsubmittedForeverWork(options)
      },
      onBackendRejected: () => {
        void recordForeverFailure()
      },
    })
  }

  return { submitted: true, declineReservation: false }
}

function mediaIdCompanionField(field: string): string {
  if (field === 'input_images') return 'input_media_ids'
  if (field === 'input_videos') return 'input_video_media_ids'
  if (field === 'input_audios') return 'input_audio_media_ids'
  return `${field}_media_id`
}

function isSchemaMediaField(name: string, schema: any): boolean {
  if (!schema) return false
  if (name === 'input_images' || name === 'input_videos' || name === 'input_audios') return true
  const type = String(schema.type || '').toLowerCase()
  const format = String(schema.format || schema['x-format'] || '').toLowerCase()
  const control = String(schema['x-control'] || '').toLowerCase()
  return (
    type === 'media' ||
    format.includes('image') ||
    format.includes('video') ||
    format.includes('audio') ||
    control.includes('image') ||
    control.includes('video') ||
    control.includes('audio') ||
    /(^|_)(image|video|audio)s?$/.test(name)
  )
}

function firstMediaId(value: any): number | null {
  const candidate = Array.isArray(value) ? value[0] : value
  const n = Number(candidate)
  return Number.isFinite(n) && n > 0 ? n : null
}

function extractMediaBatchConstantInputs(parameters: Record<string, any>, batchField: string): Record<string, number> {
  const props = tool.value?.parameter_schema?.properties || {}
  const constants: Record<string, number> = {}

  for (const [field, schema] of Object.entries(props)) {
    if (field === batchField) continue
    if (!isSchemaMediaField(field, schema)) continue

    const companion = mediaIdCompanionField(field)
    const mediaId = firstMediaId(parameters[companion] ?? parameters[`${field}_media_id`])
    if (!mediaId) continue

    constants[field] = mediaId
    delete parameters[field]
    delete parameters[companion]
    delete parameters[`${field}_media_id`]
  }

  return constants
}

// Forever mode
async function startForeverMode(concurrency: number) {
  if (!tool.value) return
  concurrency = resolveForeverConcurrency(concurrency)
  if (uiState.value.generateForeverMode) {
    await stopForeverMode()
  }
  foreverRunConcurrency.value = concurrency
  clearForeverLimitToast()
  foreverModeSessionId.value++
  uiState.value.generateForeverMode = true
  modelParams.value.randomizeSeed = true
  foreverModeIdleCount.value = 0  // Reset idle counter on start
  consecutiveFailures.value = 0
  foreverModeBatchSubmitInFlight.value = false
  workRequestQueue.value = []
  try {
    await axios.post(`${API_BASE}/generate/forever/register`, null, {
      params: {
        generator_instance_id: generatorInstanceId,
        backend_name: tool.value.generator,
        max_concurrency: concurrency,
        tool_id: tool.value.full_tool_id
      }
    })
  } catch (err) {
    console.error('Failed to register forever mode:', err)
  }
}

// The auto-stop fired. Say so, and offer to carry on: the run may have ended
// hours ago while nobody watched, so the notice stays until dismissed.
// Named for its tool, so two tools stopping at once each keep their own
// notice (identical toasts merge). It goes away with its tool page: a closed
// tab stays cached (KeepAlive), so watch the tab as well as unmount.
let foreverLimitToastId: number | null = null
let toolViewUnmounted = false
const ownTabClosed = computed(() => !!instanceScopeId && !ownTab.value)
function clearForeverLimitToast() {
  if (foreverLimitToastId != null) removeToast(foreverLimitToastId)
  foreverLimitToastId = null
}
watch(ownTabClosed, closed => {
  if (!closed) return
  clearForeverLimitToast()
  // Closing the tab ends both its assistant conversation and its Fluent prompt session
  // (not a profile switch, which swaps the whole tab list out from under this view).
  if (getCurrentProfileId() === promptAgentProfileId) {
    toolElements.closeSession()
    void promptMiniAgent.endConversation(true)
    void promptProgram.endSession()
  }
})
onBeforeUnmount(() => {
  toolViewUnmounted = true
  clearForeverLimitToast()
})
async function stopForeverModeAtLimit() {
  const limit = foreverIdleLimit.value
  await stopForeverMode()
  if (toolViewUnmounted || ownTabClosed.value) return
  foreverLimitToastId = addToast(
    `Forever stopped at ${limit}: ${toolDisplayName.value}`,
    'info',
    0,
    { label: 'Keep going', onClick: () => { void startForeverMode(foreverConcurrencySetting.value) } },
  )
}

async function stopForeverMode() {
  if (!tool.value) return
  foreverModeSessionId.value++
  uiState.value.generateForeverMode = false
  foreverModeActiveBatchId.value = null  // Clear active batch tracking
  foreverModePendingBatchCompletion.value = null
  foreverModeBatchSubmitInFlight.value = false
  workRequestQueue.value = []
  // Belt-and-suspenders: /forever/unregister below already tears down the
  // warm pool server-side, but that call can fail (caught/logged, not
  // retried) - clearing directly against the pool's own endpoint means the
  // pool doesn't outlive forever mode even if unregister doesn't land.
  if (!promptAgentScopeKey) clearPromptWarmPool()
  try {
    await axios.post(`${API_BASE}/generate/forever/unregister`, null, {
      params: {
        generator_instance_id: generatorInstanceId,
        backend_name: tool.value.generator,
        tool_id: tool.value.full_tool_id
      }
    })
  } catch (err) {
    console.error('Failed to unregister forever mode:', err)
  }
}

// Re-registers forever mode after a WebSocket reconnect, retrying with capped
// backoff until it succeeds rather than giving up after a fixed count (see
// call site in the wsConnected watcher for why a silent give-up is unsafe).
// Bails early if forever mode was stopped or restarted (new session id) while
// waiting, so an old reconnect's retry loop can't stomp on a fresh one.
async function reregisterForeverModeWithRetry() {
  if (!tool.value) return
  const session = foreverModeSessionId.value
  const stillCurrent = () =>
    uiState.value.generateForeverMode && foreverModeSessionId.value === session

  // Small initial delay to give backend HTTP routes a moment to come up.
  await new Promise(resolve => setTimeout(resolve, 500))

  const delaysMs = [1000, 2000, 4000, 8000, 8000, 8000, 8000, 8000]
  let attempt = 0
  while (stillCurrent()) {
    try {
      await axios.post(`${API_BASE}/generate/forever/register`, null, {
        params: {
          generator_instance_id: generatorInstanceId,
          backend_name: tool.value.generator,
          max_concurrency: foreverConcurrency.value,
          tool_id: tool.value.full_tool_id
        }
      })
      if (attempt > 0) submissionError.value = null
      return
    } catch (err) {
      console.error(`Failed to re-register forever mode (attempt ${attempt + 1}):`, err)
      if (attempt === 2) {
        // Surface it after a few failures so this isn't silent, but keep
        // retrying in the background rather than giving up.
        submissionError.value = 'Reconnecting generate-forever mode...'
      }
      const delay = delaysMs[Math.min(attempt, delaysMs.length - 1)]
      await new Promise(resolve => setTimeout(resolve, delay))
      attempt++
    }
  }
}

// ══════════════════════════════════════════════════════════════════════════
// Prompt-editor mini-agent: command surface + state context + undo + provide.
// The agent operates this screen with parity to the user; runTool maps each
// backend tool name to the same effect a user action has.
// ══════════════════════════════════════════════════════════════════════════

const aiPromptEditorRef = ref<InstanceType<typeof AIPromptEditor> | null>(null)
const mediaPickerRef = ref<InstanceType<typeof MediaPicker> | null>(null)

// Presets the agent can list/apply. Loaded on mount + after a save (the
// PresetPicker keeps its own copy; this is the agent's view for state_context).
const { getPresetsForTool: agentGetPresets, saveAsPreset: agentSaveAsPreset } = usePresetsApi()
const agentPresets = ref<any[]>([])
async function refreshAgentPresets() {
  const id = tool.value?.full_tool_id
  if (!id) return
  try {
    agentPresets.value = await agentGetPresets(id)
  } catch {
    /* non-fatal — presets just won't show in state_context */
  }
}

// --- Full-content undo (one snapshot per agent run; pill edits snapshot too) ---
interface EditorSnapshot {
  prompt: string
  promptOptions: any
  inputImages: any[]
  inpaintRefImages: any[]
  modelParams: Record<string, any>
  autoMarkerIds: number[]
  // The chain is part of the undo snapshot (unlike the LoRA pool, which is
  // deliberately outside it) — editing the chain is a prompt-altitude action.
  postProcessingChain: PostProcessingChain
}

const undo = usePromptEditorUndo<EditorSnapshot>({
  capture: () => ({
    prompt: globalPrefs.value.prompt,
    promptOptions: JSON.parse(JSON.stringify(globalPrefs.value.promptOptions ?? null)),
    inputImages: JSON.parse(JSON.stringify(globalPrefs.value.inputImages ?? [])),
    inpaintRefImages: JSON.parse(JSON.stringify(globalPrefs.value.inpaintRefImages ?? [])),
    modelParams: JSON.parse(JSON.stringify(modelParams.value ?? {})),
    autoMarkerIds: [...(globalPrefs.value.autoMarkerIds ?? [])],
    postProcessingChain: JSON.parse(JSON.stringify(toolChain.value)),
  }),
  restore: (snap) => {
    globalPrefs.value.prompt = snap.prompt
    aiPromptEditorRef.value?.setPromptText?.(snap.prompt)
    if (snap.promptOptions != null) globalPrefs.value.promptOptions = JSON.parse(JSON.stringify(snap.promptOptions))
    globalPrefs.value.inputImages = JSON.parse(JSON.stringify(snap.inputImages ?? []))
    globalPrefs.value.inpaintRefImages = JSON.parse(JSON.stringify(snap.inpaintRefImages ?? []))
    modelParams.value = JSON.parse(JSON.stringify(snap.modelParams ?? {}))
    globalPrefs.value.autoMarkerIds = [...(snap.autoMarkerIds ?? [])]
    if (snap.postProcessingChain) {
      toolChain.value = normalizeChain(snap.postProcessingChain)
    }
  },
})

// --- Helpers ---------------------------------------------------------------

// Keys that are NOT plain parameters: loras and seed have dedicated tools, and
// the resolution controls (width/height/megapixels/aspect_ratio/image_size) are
// driven only through set_resolution. Excluding them keeps
// state_context.parameter_schema consistent with the agent_system_prompt, which
// tells the model these size keys live in state_context.resolution, not
// parameter_schema.
const PARAM_SCHEMA_EXCLUDE = new Set([
  'loras', 'seed',
  'width', 'height', 'megapixels', 'aspect_ratio', 'image_size',
])

// Param schema map: name -> { type, min, max, step, enum }. Drawn from the
// tool's parameter_schema so the agent never sets an out-of-range value.
function getParamSchemaMap(): Record<string, any> {
  const props = parameterSchema.value?.properties || {}
  const out: Record<string, any> = {}
  for (const [name, raw] of Object.entries<any>(props)) {
    if (PARAM_SCHEMA_EXCLUDE.has(name)) continue
    // The upscale picker (scale factor / short-edge) is a dedicated control fed
    // by UI-only keys (scaleFactor/resolutionMode/targetResolution), driven via
    // set_resolution. Its backing schema param (e.g. `resolution`) must NOT leak
    // into parameter_schema, or the agent would set_parameter a key the picker
    // ignores — reporting success while the UI never moves.
    if (raw['x-control'] === 'upscale_resolution') continue
    // Keyframes are structured media, edited on their own timeline.
    if (raw['x-control'] === 'keyframes') continue
    const entry: any = { type: raw.type || 'string' }
    if (raw.minimum != null) entry.min = raw.minimum
    if (raw.maximum != null) entry.max = raw.maximum
    if (raw['x-step'] != null || raw.step != null) entry.step = raw['x-step'] ?? raw.step
    if (Array.isArray(raw.enum)) entry.enum = raw.enum
    out[name] = entry
  }
  return out
}

// Coerce/validate a parameter value against its schema. Returns { value } or { error }.
function coerceParamValue(name: string, value: any): { value?: any; error?: string } {
  const schema = getParamSchemaMap()[name]
  if (!schema) return { error: `Unknown parameter "${name}". See parameter_schema for valid keys.` }
  if (schema.enum && !schema.enum.includes(value)) {
    return { error: `Invalid value for "${name}". Allowed: ${schema.enum.join(', ')}.` }
  }
  if (schema.type === 'number' || schema.type === 'integer') {
    let num = Number(value)
    if (Number.isNaN(num)) return { error: `"${name}" expects a number.` }
    if (schema.type === 'integer') num = Math.round(num)
    if (schema.min != null && num < schema.min) return { error: `"${name}" min is ${schema.min}.` }
    if (schema.max != null && num > schema.max) return { error: `"${name}" max is ${schema.max}.` }
    return { value: num }
  }
  if (schema.type === 'boolean') {
    // Values arrive as strings from the agent — parse, don't truthy-coerce
    // ("false" is a truthy string).
    if (typeof value === 'string') {
      const v = value.trim().toLowerCase()
      return { value: v === 'true' || v === '1' || v === 'yes' || v === 'on' }
    }
    return { value: !!value }
  }
  return { value: String(value) }
}

// Resolve a LoRA reference (name or path) against available + selected lists.
function resolveLora(ref: string): { path: string; name: string } | null {
  if (!ref) return null
  const needle = ref.toLowerCase().trim()
  const pool: Array<{ path: string; name: string }> = availableLoras.value.map((l: any) => ({ path: l.path, name: l.name }))
  // Exact path or name first.
  let hit = pool.find(l => l.path.toLowerCase() === needle || l.name.toLowerCase() === needle)
  if (hit) return hit
  // Substring on name or path.
  hit = pool.find(l => l.name.toLowerCase().includes(needle) || l.path.toLowerCase().includes(needle))
  if (hit) return hit
  // Keyword overlap.
  const tokens = needle.split(/\s+/).filter(Boolean)
  hit = pool.find(l => {
    const hay = (l.name + ' ' + l.path).toLowerCase()
    return tokens.every(t => hay.includes(t))
  })
  return hit || null
}

// Resolve a chain step reference — step id, 1-based position, or name — to
// its index in toolChain. Returns an error string when nothing matches.
function resolveChainStep(ref: any): { step: ChainStep; index: number } | string {
  const steps = toolChain.value.steps
  if (!steps.length) return 'The post-processing chain is empty.'
  const want = String(ref ?? '').trim()
  if (!want) return 'A step reference (id, position, or name) is required.'
  // Exact id
  let index = steps.findIndex(s => s.id === want)
  // 1-based position
  if (index < 0 && /^\d+$/.test(want)) {
    const pos = parseInt(want, 10) - 1
    if (pos >= 0 && pos < steps.length) index = pos
  }
  // Name (tool name / filter id) substring
  if (index < 0) {
    const needle = want.toLowerCase()
    index = steps.findIndex(s =>
      (s.kind === 'tool' ? `${s.tool_name || ''} ${s.tool_id || ''}` : (s.filter_id || ''))
        .toLowerCase().includes(needle)
    )
  }
  if (index < 0) {
    return `No chain step matches "${want}". See state_context.post_processing.steps.`
  }
  return { step: steps[index], index }
}

// Mutate the chain immutably so the tool-state watcher and panel both react.
function updateToolChainSteps(mutate: (steps: ChainStep[]) => ChainStep[]) {
  toolChain.value = { ...toolChain.value, steps: mutate([...toolChain.value.steps]) }
}

// Drive the resolution picker(s) with parity to the user. Resolution is a
// dedicated multi-mode control, not a parameter_schema entry, so it gets its
// own command. Reuses the same math the pickers use.
function setResolution(args: { width?: number; height?: number; megapixels?: number; aspect_ratio?: string; image_size?: string; scale_factor?: number; target_resolution?: number }): string {
  const roundTo8 = (n: number) => Math.max(8, Math.round(n / 8) * 8)
  const hasW = args.width != null, hasH = args.height != null
  const hasMP = args.megapixels != null
  const hasAR = args.aspect_ratio != null
  const hasIS = args.image_size != null
  const changed: string[] = []

  // Upscale picker: a dedicated multi-mode control fed by UI-only keys
  // (scaleFactor + relative mode, or targetResolution + pixels mode). Write
  // those keys directly so the picker reacts — never the schema `resolution`
  // param, which the picker ignores.
  if (showUpscalePicker.value) {
    if (args.scale_factor != null) {
      const sf = Math.min(4, Math.max(0.5, Number(args.scale_factor)))
      if (Number.isNaN(sf)) return 'scale_factor must be a number (e.g. 2 for 2×).'
      modelParams.value.resolutionMode = 'relative'
      modelParams.value.scaleFactor = sf
      return `Set upscale to ${sf}×.`
    }
    if (args.target_resolution != null) {
      const px = Math.round(Math.min(4320, Math.max(480, Number(args.target_resolution))))
      if (Number.isNaN(px)) return 'target_resolution must be a number of pixels (short edge).'
      modelParams.value.resolutionMode = 'pixels'
      modelParams.value.targetResolution = px
      return `Set target resolution to ${px}px (short edge).`
    }
    return 'Provide scale_factor (e.g. 2 for 2×) or target_resolution (short edge in px).'
  }

  // Allowed-dimensions tools: snap request to the nearest permitted dimension.
  if (allowedDimensions.value && allowedDimensions.value.length) {
    const dims = allowedDimensions.value
    let targetAspect: number | null = null
    let targetArea: number | null = null
    if (hasW && hasH) { targetAspect = Number(args.width) / Number(args.height); targetArea = Number(args.width) * Number(args.height) }
    else if (hasAR) targetAspect = aspectRatioToDecimal(String(args.aspect_ratio))
    if (hasMP) targetArea = Number(args.megapixels) * 1_000_000
    if (targetAspect == null && targetArea == null) return 'Provide a width/height, aspect_ratio, or megapixels.'
    const curW = Number(modelParams.value.width) || dims[0][0]
    const curH = Number(modelParams.value.height) || dims[0][1]
    const want = hasW && hasH && !hasMP && !hasAR
      ? { width: Number(args.width), height: Number(args.height) }
      : dimensionsForAreaAndAspect(targetArea ?? curW * curH, targetAspect ?? curW / curH)
    if (!want) return 'Provide a width/height, aspect_ratio, or megapixels.'
    // Image jobs are planned from the requested size (shape kept, output
    // cropped when needed); video takes the nearest supported pair.
    const [w, h] = outputsVideo.value ? nearestAllowed(dims, want.width, want.height) : [want.width, want.height]
    onResolutionUpdate(w, h)
    const out = resolveResolution(resolutionPolicy.value, drivingImage.value, schemaPropsForResolution.value, resolveOptions.value).output
    return `Set resolution to ${out[0]}×${out[1]} (nearest supported).`
  }

  // Width/height tools (the user may express size as megapixels and/or aspect).
  if (hasWidthHeight.value && !hasMegapixels.value) {
    if (hasW && hasH && !hasMP && !hasAR) {
      const w = roundTo8(Number(args.width)), h = roundTo8(Number(args.height))
      onResolutionUpdate(w, h)
      changed.push(`${w}×${h}`)
    } else {
      const curW = Number(modelParams.value.width) || 1024
      const curH = Number(modelParams.value.height) || 1024
      const area = hasMP ? Number(args.megapixels) * 1_000_000 : (curW * curH)
      const aspect = hasAR ? aspectRatioToDecimal(String(args.aspect_ratio))
        : (hasW && hasH ? Number(args.width) / Number(args.height) : curW / curH)
      const dims = dimensionsForAreaAndAspect(area, aspect)
      if (dims) {
        const w = roundTo8(dims.width), h = roundTo8(dims.height)
        onResolutionUpdate(w, h)
        changed.push(`${w}×${h}`)
      }
    }
  }

  // Aspect-ratio picker tools (e.g. Gemini).
  if (hasAspectRatio.value) {
    if (hasAR) {
      const ar = String(args.aspect_ratio)
      if (aspectRatioChoices.value.length && !aspectRatioChoices.value.includes(ar)) {
        return `Aspect ratio "${ar}" not available. Options: ${aspectRatioChoices.value.join(', ')}.`
      }
      modelParams.value.aspect_ratio = ar
      changed.push(`aspect ${ar}`)
    }
    if (hasIS) {
      const is = String(args.image_size)
      if (imageSizeChoices.value.length && !imageSizeChoices.value.includes(is)) {
        return `Image size "${is}" not available. Options: ${imageSizeChoices.value.join(', ')}.`
      }
      modelParams.value.image_size = is
      changed.push(`size ${is}`)
    }
  }

  // Megapixels picker tools.
  if (hasMegapixels.value) {
    if (hasMP) {
      modelParams.value.megapixels = Number(args.megapixels)
      changed.push(`${Number(args.megapixels)}MP`)
    } else if (hasW && hasH) {
      const mp = (Number(args.width) * Number(args.height)) / 1_000_000
      modelParams.value.megapixels = mp
      changed.push(`${mp.toFixed(2)}MP`)
    }
  }

  if (!changed.length) return 'No applicable resolution control for this tool, or no recognized arguments.'
  return `Set resolution: ${changed.join(', ')}.`
}

// --- Tool-targeted skills ---------------------------------------------------
// Skills whose `environments.tool` matches this tool's task types auto-activate:
// their bodies ride state_context.notes.skill_guidance into the prompt agent.

const { listSkills: listSkillsApi, getSkillContent, skillEligibleForTool } = useStimpacksApi()
const activeToolSkills = ref<Skill[]>([])
const toolSkillGuidance = ref('')

async function loadToolSkills() {
  const taskTypes = tool.value?.task_types || []
  if (!taskTypes.length) {
    activeToolSkills.value = []
    toolSkillGuidance.value = ''
    return
  }
  try {
    const all = await listSkillsApi()
    const eligible = all.filter(s => skillEligibleForTool(s, taskTypes))
    activeToolSkills.value = eligible
    const bodies = await Promise.all(eligible.map(async s => {
      try {
        const detail = await getSkillContent(s.qualified_name)
        return `## Skill: ${s.display_name}\n\n${detail.content}`
      } catch {
        return null
      }
    }))
    toolSkillGuidance.value = bodies.filter(Boolean).join('\n\n---\n\n')
  } catch {
    activeToolSkills.value = []
    toolSkillGuidance.value = ''
  }
}
watch(() => tool.value?.full_tool_id, () => { void loadToolSkills() }, { immediate: true })

// --- State context ---------------------------------------------------------

function getStateContext(): Record<string, any> {
  const ctx: Record<string, any> = {}

  const activeElements = toolElements.agentState()
  if (activeElements) ctx.active_elements = activeElements

  if (tool.value) {
    ctx.current_tool = {
      full_tool_id: tool.value.full_tool_id,
      name: tool.value.name,
      task_types: tool.value.task_types || [],
    }
  }

  if (hasPrompt.value) {
    ctx.prompt = globalPrefs.value.prompt || ''
    // The prompt menu, in set_prompting's words.
    ctx.prompt_options = serializePromptOptions({
      rawMode: rawMode.value,
      directMode: directMode.value,
      promptBrand: PROMPT_BRAND,
      llmUnconfigured: llmUnconfigured.value,
      detailName: AGENT_DETAIL_NAMES[enhanceLevel.value],
      variety: globalPrefs.value.promptOptions?.variety,
    })
  }

  // Parameters: current values + schema.
  const schemaMap = getParamSchemaMap()
  const paramNames = Object.keys(schemaMap)
  if (paramNames.length) {
    const params: Record<string, any> = {}
    for (const name of paramNames) {
      params[name] = modelParams.value[name]
    }
    // Seed is special (not in schemaMap) — surface current value + randomize flag.
    params.seed = modelParams.value.seed ?? null
    params.randomize_seed = modelParams.value.randomizeSeed ?? true
    ctx.parameters = params
    ctx.parameter_schema = schemaMap
  }

  // Reference images.
  if (mediaInputConfig.value?.accept === 'image') {
    const imgs = globalPrefs.value.inputImages || []
    if (imgs.length) {
      ctx.reference_images = imgs.map((img: any, index: number) => ({
        index,
        filename: img.filename,
        width: img._originalWidth ?? img.width ?? null,
        height: img._originalHeight ?? img.height ?? null,
        flip: {
          horizontal: !!img._flip?.horizontal,
          vertical: !!img._flip?.vertical,
          rotation: ((img._flip?.rotation ?? 0) % 360 + 360) % 360,
        },
        preprocessor: img._preprocessor ?? null,
        crop: img._crop ?? null,
        scale: img._scale ?? null,
        extend: img._extendPadding ?? null,
      }))
    }
  }

  // Inpaint mask. Present only when the screen has a mask editor — its
  // presence is what tells the agent the mask_* tools apply here.
  if (hasMask.value) {
    const me = maskEditorRef.value
    const src = inpaintSourceImage.value
    ctx.mask = {
      source_image: src ? {
        filename: (src as any).filename ?? null,
        width: (src as any).width ?? null,
        height: (src as any).height ?? null,
      } : null,
      has_mask: me?.hasMask?.() ?? false,
      coverage_percent: me?.hasMask?.() ? Math.round((me?.maskCoveragePercent?.() ?? 0) * 10) / 10 : 0,
      expand_contract_default_percent: unwrapMaybeRef((me as any)?.expandContractPercent, 15),
      note: 'Masked areas are what generation REPLACES. mask_subject/unmask_subject segment by description; the prompt describes what fills the masked area.',
    }
  }

  // Resolution — a dedicated control, NOT a parameter_schema entry. Surface the
  // active mode + current value + allowed options so the agent can drive it.
  const res: Record<string, any> = {}
  if (showUpscalePicker.value) {
    // Upscaler: drive via set_resolution with scale_factor (relative) or
    // target_resolution (absolute short-edge px). Surface both the current
    // values and input/output dims so the agent can convert either way.
    res.mode = 'upscale'
    res.scale_mode = (modelParams.value.resolutionMode || 'relative') === 'pixels' ? 'target_resolution' : 'scale_factor'
    res.scale_factor = modelParams.value.scaleFactor ?? 2
    res.target_resolution = modelParams.value.targetResolution ?? 1080
    if (inputImageWidth.value && inputImageHeight.value) {
      res.input_width = inputImageWidth.value
      res.input_height = inputImageHeight.value
    }
    res.note = 'Upscaler. set_resolution with scale_factor (e.g. 2 for 2×, range 0.5–4) or target_resolution (short edge px, 480–4320). target_resolution applies to the short edge; aspect ratio is preserved.'
  } else if (allowedDimensions.value && allowedDimensions.value.length) {
    res.mode = 'allowed_dimensions'
    res.allowed_dimensions = allowedDimensions.value
    res.width = modelParams.value.width ?? null
    res.height = modelParams.value.height ?? null
  } else {
    if (hasWidthHeight.value && !hasMegapixels.value) {
      res.mode = 'width_height'
      res.width = modelParams.value.width ?? null
      res.height = modelParams.value.height ?? null
      res.note = 'pixels; you may also pass megapixels and/or aspect_ratio and they will be converted'
    }
    if (hasMegapixels.value) {
      res.mode = 'megapixels'
      res.megapixels = modelParams.value.megapixels ?? null
    }
    if (hasAspectRatio.value) {
      res.aspect_ratio = modelParams.value.aspect_ratio || '1:1'
      res.aspect_ratio_choices = aspectRatioChoices.value
      if (imageSizeChoices.value.length) {
        res.image_size = modelParams.value.image_size || null
        res.image_size_choices = imageSizeChoices.value
      }
    }
  }
  if (Object.keys(res).length) ctx.resolution = res

  // The prepared prompt's choices: what each image draws (see generate's draw_seed).
  const serializedChoices = serializePromptChoices(promptProgram)
  if (serializedChoices?.length) {
    ctx.prompt_choices = serializedChoices
  }

  // LoRAs (selected only — never dump available).
  if (hasLoras.value && toolLoras.value.length) {
    ctx.loras = {
      selected: toolLoras.value.map(l => {
        const match = availableLoras.value.find((a: any) => a.path === l.lora)
        const note = loraNotes.items.value[l.lora]?.note
        return {
          name: match?.name || l.lora,
          path: l.lora,
          weight: l.weight,
          enabled: l.enabled,
          ...(note ? { trigger_words: note.trigger_words, notes: note.notes } : {}),
        }
      }),
    }
  }

  // Post-processing chain — current steps (with ids for addressing) plus the
  // built-in filter ids the agent can add. STP tool steps are resolved by
  // name via add_chain_step.
  ctx.post_processing = {
    enabled: toolChain.value.enabled,
    steps: toolChain.value.steps.map((s, i) => ({
      id: s.id,
      position: i + 1,
      kind: s.kind,
      name: s.kind === 'tool' ? (s.tool_name || s.tool_id) : s.filter_id,
      ...(s.kind === 'tool' ? { tool_id: s.tool_id, task_type: s.task_type } : { filter_id: s.filter_id }),
      enabled: s.enabled,
      settings: s.settings,
    })),
    available_filters: CHAIN_FILTER_DEFS.map(f => ({ id: f.id, label: f.label, params: f.params.map(p => p.name) })),
  }

  // Markers. set_auto_markers works by name, so surface the current selection
  // as names too (not raw ids) — otherwise the agent can't tell what's applied.
  const availableMarkers = jobsManager?.availableMarkers.value || []
  if (availableMarkers.length) {
    const selectedIds = new Set(globalPrefs.value.autoMarkerIds || [])
    ctx.markers = {
      note: 'Auto-markers are attached (like a tag) to images this page GENERATES from now on — not to the settings or existing media.',
      available: availableMarkers.map((m: any) => ({ id: m.id, name: m.name })),
      selected: availableMarkers.filter((m: any) => selectedIds.has(m.id)).map((m: any) => m.name),
    }
  }

  // Batch size — images queued per Run click (set_batch_size).
  ctx.batch_size = uiState.value.batchSize ?? 1

  // Forever mode.
  ctx.forever = {
    active: uiState.value.generateForeverMode ?? false,
    concurrency: foreverConcurrency.value,
    idle_limit: foreverIdleLimit.value,
  }

  // Presets.
  ctx.presets = {
    available: agentPresets.value.map((p: any) => ({ id: p.id, name: p.name })),
    active: activePreset.value?.name ?? null,
    modified: !!isModified.value,
  }

  // Per-tool agent Instructions — the user's standing guidance for this tool,
  // edited via set/edit_instructions. Always surface (even when empty) so the
  // agent knows the current text for surgical edits.
  ctx.notes = {
    instructions: globalPrefs.value.agentInstructions || '',
  }

  // Tool-targeted skill bodies (auto-active by task_type match). The backend
  // lifts this out of the state JSON and injects it as its own reminder.
  if (toolSkillGuidance.value) {
    ctx.notes.skill_guidance = toolSkillGuidance.value
  }

  return ctx
}

// --- Command surface (runTool) ---------------------------------------------

// defineExpose usually unwraps refs on the child instance, but be tolerant of
// both shapes when reading numbers off component refs.
function unwrapMaybeRef(v: any, fallback: number): number {
  if (typeof v === 'number') return v
  if (v && typeof v.value === 'number') return v.value
  return fallback
}

async function runTool(name: string, args: any): Promise<string> {
  args = args || {}
  const editor = aiPromptEditorRef.value
  const picker = mediaPickerRef.value
  const imgs = () => globalPrefs.value.inputImages || []

  switch (name) {
    // ── Prompt ──
    case 'set_prompt': {
      const text = String(args.text ?? '')
      globalPrefs.value.prompt = text
      editor?.setPromptText?.(text)
      return 'ok'
    }
    case 'edit_prompt': {
      const oldStr = String(args.old_string ?? '')
      const newStr = String(args.new_string ?? '')
      const current = globalPrefs.value.prompt || ''
      // On an empty prompt, the only edit that can match is writing the first text.
      const writingEmpty = !oldStr && !current.trim()
      if (!writingEmpty && (!oldStr || !current.includes(oldStr))) {
        return `old_string not found in the prompt. Current prompt: ${JSON.stringify(current)}`
      }
      const updated = writingEmpty
        ? newStr
        : args.replace_all
          ? current.split(oldStr).join(newStr)
          : current.replace(oldStr, newStr)
      globalPrefs.value.prompt = updated
      editor?.setPromptText?.(updated)
      return 'ok'
    }
    case 'clear_prompt': {
      globalPrefs.value.prompt = ''
      editor?.setPromptText?.('')
      return 'ok'
    }

    // ── Parameters ──
    case 'set_parameter': {
      const pname = String(args.name ?? '')
      const { value, error } = coerceParamValue(pname, args.value)
      if (error) return `Error: ${error}`
      modelParams.value[pname] = value
      return `Set ${pname} = ${JSON.stringify(value)}`
    }
    case 'set_seed': {
      const v = args.value
      if (v == null) {
        modelParams.value.seed = null
        return 'Cleared seed.'
      }
      const num = Math.round(Number(v))
      if (Number.isNaN(num)) return 'Error: seed must be an integer or null.'
      modelParams.value.seed = num
      modelParams.value.randomizeSeed = false
      return `Set seed = ${num} (randomize off).`
    }
    case 'set_randomize_seed': {
      modelParams.value.randomizeSeed = !!args.enabled
      return `Randomize seed ${args.enabled ? 'on' : 'off'}.`
    }
    case 'set_batch_size': {
      const num = Math.round(Number(args.size))
      if (Number.isNaN(num)) return 'Error: batch size must be an integer.'
      const clamped = Math.min(8, Math.max(1, num))
      uiState.value.batchSize = clamped
      return `Set batch size = ${clamped} (image${clamped === 1 ? '' : 's'} per run).`
    }
    case 'set_resolution':
      return setResolution(args || {})

    // ── Reference images ──
    case 'flip_image':
      if (!picker?.flipImage) return 'No reference-image input on this tool.'
      return await picker.flipImage(Number(args.index), args.axis)
    case 'rotate_image':
      if (!picker?.rotateImage) return 'No reference-image input on this tool.'
      return await picker.rotateImage(Number(args.index), args.direction)
    case 'crop_image':
      if (!picker?.cropImage) return 'No reference-image input on this tool.'
      return await picker.cropImage(Number(args.index), args)
    case 'reset_image_transforms':
      if (!picker?.resetImageTransforms) return 'No reference-image input on this tool.'
      return await picker.resetImageTransforms(Number(args.index))
    case 'preprocess_image':
      if (!picker?.preprocessImage) return 'No reference-image input on this tool.'
      return await picker.preprocessImage(Number(args.index), args.preprocessor)
    case 'scale_image':
      if (!picker?.scaleImage) return 'No reference-image input on this tool.'
      return await picker.scaleImage(Number(args.index), args)
    case 'extend_image':
      if (!picker?.extendImage) return 'No reference-image input on this tool.'
      return await picker.extendImage(Number(args.index), args)
    case 'remove_image': {
      const i = Number(args.index)
      const list = imgs()
      if (!list[i]) return `No image at index ${i} (there are ${list.length}).`
      globalPrefs.value.inputImages = list.filter((_: any, idx: number) => idx !== i)
      return `Removed image ${i}.`
    }
    case 'clear_images': {
      const n = imgs().length
      globalPrefs.value.inputImages = []
      return `Cleared ${n} reference image(s).`
    }
    case 'reorder_image': {
      const from = Number(args.from_index)
      const to = Number(args.to_index)
      const list = [...imgs()]
      if (!list[from]) return `No image at index ${from} (there are ${list.length}).`
      if (to < 0 || to >= list.length) return `to_index ${to} out of range (0-${list.length - 1}).`
      const [moved] = list.splice(from, 1)
      list.splice(to, 0, moved)
      globalPrefs.value.inputImages = list
      return `Moved image ${from} → ${to}.`
    }

    // ── Inpaint mask ──
    case 'mask_subject':
    case 'unmask_subject':
    case 'expand_mask':
    case 'contract_mask':
    case 'invert_mask':
    case 'clear_mask': {
      if (!hasMask.value) return 'This tool has no mask editor.'
      const me: any = maskEditorRef.value
      if (!me) return 'Mask editor not available.'
      const srcPath = inpaintSourceImage.value?.path
      const coverage = () => `${Math.round((me.maskCoveragePercent?.() ?? 0) * 10) / 10}% of the image masked`

      if (name === 'expand_mask' || name === 'contract_mask') {
        if (!me.hasMask?.()) return 'No mask to adjust yet.'
        const pRaw = Number(args.percent)
        const percent = Number.isFinite(pRaw) && pRaw > 0
          ? Math.min(100, pRaw)
          : unwrapMaybeRef(me.expandContractPercent, 15)
        if (name === 'expand_mask') me.expandMask?.(percent)
        else me.contractMask?.(percent)
        return `${name === 'expand_mask' ? 'Expanded' : 'Contracted'} mask by ${percent}% — ${coverage()}.`
      }
      if (name === 'invert_mask') {
        me.invertMask?.()
        return `Inverted mask — ${coverage()}.`
      }
      if (name === 'clear_mask') {
        if (!me.hasMask?.()) return 'Mask is already empty.'
        me.clearMask?.()
        return 'Cleared mask.'
      }

      // mask_subject / unmask_subject — SAM3 segmentation, the same path the
      // mask assistant input uses.
      if (!srcPath) return 'No source image set — add one before masking.'
      const subject = String(args.subject ?? '').trim()
      if (!subject) return 'Error: subject is required.'
      const isUnmask = name === 'unmask_subject'
      if (isUnmask && !me.hasMask?.()) return 'No mask to remove from yet.'
      const plural = !!args.plural
      try {
        const resp = await axios.post(`${API_BASE}/mask/segment`, {
          image_path: srcPath,
          prompt: subject,
          return_all_above_threshold: plural,
        })
        const seg = resp.data
        if (!seg.success) return `No regions found for "${subject}"${seg.error ? ` (${seg.error})` : ''}.`
        const masks: string[] = plural && seg.mask_data_urls?.length
          ? seg.mask_data_urls
          : (seg.mask_data_url ? [seg.mask_data_url] : [])
        if (!masks.length) return `No regions found for "${subject}".`
        if (!isUnmask) me.saveToUndoStack?.()
        let applied = 0
        for (const maskUrl of masks) {
          if (isUnmask) {
            await me.subtractMaskFromDataUrl?.(maskUrl)
          } else {
            const mode = args.mode === 'add' || applied > 0 ? 'add' : 'replace'
            await me.applyMaskFromDataUrl?.(maskUrl, mode)
          }
          applied++
        }
        return `${isUnmask ? 'Unmasked' : 'Masked'} "${subject}" (${applied} region${applied === 1 ? '' : 's'}) — ${coverage()}.`
      } catch (err: any) {
        const detail = err.response?.data?.detail
        return `Segmentation failed: ${(typeof detail === 'string' ? detail : detail?.message) || err.message}`
      }
    }

    // ── LoRAs ──
    case 'search_loras': {
      const q = String(args.query ?? '').toLowerCase().trim()
      const tokens = q.split(/\s+/).filter(Boolean)
      const matches = availableLoras.value.filter((l: any) => {
        const hay = (l.name + ' ' + l.path).toLowerCase()
        return tokens.length === 0 || tokens.every(t => hay.includes(t))
      }).slice(0, 10)
      if (!matches.length) return `No LoRAs match "${args.query}".`
      return `Matches:\n${matches.map((l: any) => {
        const words = loraNotes.items.value[l.path]?.note?.trigger_words ?? []
        return `- ${l.name} (${l.path})${words.length ? ` trigger words: ${words.join(', ')}` : ''}`
      }).join('\n')}`
    }
    case 'set_lora_weight': {
      if (!hasLoras.value) return 'This tool does not support LoRAs.'
      const match = resolveLora(String(args.lora ?? ''))
      if (!match) return `No LoRA found matching "${args.lora}". Use search_loras.`
      const weight = Number(args.weight)
      if (Number.isNaN(weight)) return 'Error: weight must be a number.'
      const existing = toolLoras.value.find(l => l.lora === match.path)
      if (existing) {
        toolLoras.value = toolLoras.value.map(l => l.lora === match.path ? { ...l, weight } : l)
      } else {
        toolLoras.value = [...toolLoras.value, { lora: match.path, weight, enabled: true }]
      }
      return `Set ${match.name} weight = ${weight}${existing ? '' : ' (added)'}.`
    }
    case 'set_lora_enabled': {
      if (!hasLoras.value) return 'This tool does not support LoRAs.'
      const match = resolveLora(String(args.lora ?? ''))
      if (!match) return `No LoRA found matching "${args.lora}". Use search_loras.`
      const enabled = !!args.enabled
      const existing = toolLoras.value.find(l => l.lora === match.path)
      if (existing) {
        toolLoras.value = toolLoras.value.map(l => l.lora === match.path ? { ...l, enabled } : l)
      } else {
        toolLoras.value = [...toolLoras.value, { lora: match.path, weight: 1.0, enabled }]
      }
      return `${enabled ? 'Enabled' : 'Disabled'} ${match.name}${existing ? '' : ' (added)'}.`
    }

    // ── Post-processing chain ──
    case 'set_postprocessing_enabled': {
      const enabled = !!args.enabled
      toolChain.value = { ...toolChain.value, enabled }
      return `Post-processing ${enabled ? 'on' : 'off'} (${toolChain.value.steps.length} step${toolChain.value.steps.length === 1 ? '' : 's'}).`
    }
    case 'add_chain_step': {
      const kind = args.kind === 'filter' ? 'filter' : args.kind === 'tool' ? 'tool' : null
      if (!kind) return 'Error: kind must be "tool" or "filter".'
      const ref = String(args.ref ?? '').trim()
      if (!ref) return 'Error: ref is required (filter id, or STP tool name/id).'

      let step: ChainStep
      if (kind === 'filter') {
        const needle = ref.toLowerCase()
        const def = CHAIN_FILTER_DEFS.find(f => f.id === needle)
          || CHAIN_FILTER_DEFS.find(f => f.label.toLowerCase() === needle)
          || CHAIN_FILTER_DEFS.find(f => f.id.includes(needle) || f.label.toLowerCase().includes(needle))
        if (!def) {
          return `No built-in filter matches "${ref}". Available: ${CHAIN_FILTER_DEFS.map(f => f.id).join(', ')}.`
        }
        step = {
          id: newStepId(),
          kind: 'filter',
          enabled: true,
          filter_id: def.id,
          settings: { ...getChainFilterDefaults(def.id), ...(args.settings || {}) },
        }
      } else {
        let tools: ProviderTool[] = []
        try {
          tools = (await fetchProvidersAndTools()).tools
        } catch {
          return 'Error: could not load the tool catalog.'
        }
        const chainTypes = new Set<string>(CHAIN_TOOL_TASK_TYPES)
        const candidates = tools.filter(t => {
          if (t.full_tool_id === fullToolIdFromProps) return false
          const tts = (t.task_types?.length ? t.task_types : [t.task_type])
          return tts.some(tt => chainTypes.has(tt))
        })
        const needle = ref.toLowerCase()
        const match = candidates.find(t => t.full_tool_id.toLowerCase() === needle)
          || candidates.find(t => t.name.toLowerCase() === needle)
          || candidates.find(t => t.name.toLowerCase().includes(needle) || t.full_tool_id.toLowerCase().includes(needle))
        if (!match) {
          const sample = candidates.slice(0, 8).map(t => t.name).join(', ')
          return `No chain-compatible STP tool matches "${ref}".${sample ? ` Some options: ${sample}.` : ''}`
        }
        const tts = (match.task_types?.length ? match.task_types : [match.task_type])
          .filter(tt => chainTypes.has(tt))
        const taskType = tts.find(tt => stepInputMedia(tt, 'tool') === 'image') || tts[0]
        step = {
          id: newStepId(),
          kind: 'tool',
          enabled: true,
          tool_id: match.full_tool_id,
          task_type: taskType,
          tool_name: match.name,
          settings: { ...(args.settings || {}) },
        }
      }

      const steps = toolChain.value.steps
      // Default position: the latest stage that accepts the step's input type
      // (an image step lands before the chain's video transition).
      const baseType = outputsVideo.value ? 'video' : 'image'
      const smart = defaultInsertIndex(toolChain.value, stepAcceptedMedia(step), baseType)
      let pos = smart < 0 ? steps.length : smart
      if (args.position != null) {
        const p = Math.round(Number(args.position)) - 1
        if (!Number.isNaN(p)) pos = Math.max(0, Math.min(steps.length, p))
      }
      updateToolChainSteps(list => {
        list.splice(pos, 0, step)
        return list
      })
      return `Added ${kind} step "${step.kind === 'tool' ? step.tool_name : step.filter_id}" at position ${pos + 1} (id ${step.id}).`
    }
    case 'remove_chain_step': {
      const hit = resolveChainStep(args.step)
      if (typeof hit === 'string') return hit
      updateToolChainSteps(list => list.filter((_, i) => i !== hit.index))
      return `Removed step ${hit.index + 1} (${hit.step.kind === 'tool' ? hit.step.tool_name : hit.step.filter_id}).`
    }
    case 'reorder_chain_step': {
      const hit = resolveChainStep(args.step)
      if (typeof hit === 'string') return hit
      const to = Math.round(Number(args.to_position)) - 1
      if (Number.isNaN(to) || to < 0 || to >= toolChain.value.steps.length) {
        return `to_position out of range (1-${toolChain.value.steps.length}).`
      }
      updateToolChainSteps(list => {
        const [moved] = list.splice(hit.index, 1)
        list.splice(to, 0, moved)
        return list
      })
      return `Moved step to position ${to + 1}.`
    }
    case 'configure_chain_step': {
      const hit = resolveChainStep(args.step)
      if (typeof hit === 'string') return hit
      const settings = args.settings
      if (!settings || typeof settings !== 'object') return 'Error: settings must be an object.'
      if (hit.step.kind === 'filter') {
        const def = getChainFilterDef(hit.step.filter_id || '')
        const valid = new Set((def?.params || []).map(p => p.name))
        const unknown = Object.keys(settings).filter(k => !valid.has(k))
        if (unknown.length) {
          return `Unknown setting(s) ${unknown.join(', ')} for filter "${hit.step.filter_id}". Valid: ${[...valid].join(', ')}.`
        }
      }
      updateToolChainSteps(list => {
        list[hit.index] = { ...list[hit.index], settings: { ...list[hit.index].settings, ...settings } }
        return list
      })
      return `Updated settings on step ${hit.index + 1}: ${Object.keys(settings).join(', ')}.`
    }
    case 'set_chain_step_enabled': {
      const hit = resolveChainStep(args.step)
      if (typeof hit === 'string') return hit
      const enabled = !!args.enabled
      updateToolChainSteps(list => {
        list[hit.index] = { ...list[hit.index], enabled }
        return list
      })
      return `${enabled ? 'Enabled' : 'Disabled'} step ${hit.index + 1}.`
    }

    // ── Markers ──
    case 'set_auto_markers': {
      const available = jobsManager?.availableMarkers.value || []
      const requested: string[] = Array.isArray(args.markers) ? args.markers : []
      const ids: number[] = []
      const names: string[] = []
      const unmatched: string[] = []
      for (const nm of requested) {
        const m = available.find((a: any) => a.name.toLowerCase() === String(nm).toLowerCase())
          || available.find((a: any) => a.name.toLowerCase().includes(String(nm).toLowerCase()))
        if (m) { ids.push(m.id); names.push(m.name) }
        else unmatched.push(nm)
      }
      globalPrefs.value.autoMarkerIds = ids
      const suffix = unmatched.length ? ` (not found: ${unmatched.join(', ')})` : ''
      if (!ids.length) return `Turned off auto-marking — new generations won't be auto-marked${suffix}.`
      return `New generations on this page will be auto-marked "${names.join('", "')}"${suffix}.`
    }

    // ── Prompting (the prompt menu) and choices ──
    case 'set_prompting': {
      return runSetPrompting(args, {
        promptBrand: PROMPT_BRAND,
        detailNames: AGENT_DETAIL_NAMES,
        setMode: (way) => {
          globalPrefs.value.promptOptions = {
            ...(globalPrefs.value.promptOptions || {}),
            raw: way === 'raw' || undefined,
            direct: way === 'direct' || undefined,
          }
        },
        setDetail: (level) => setDetailLevel(level as EnhanceLevel),
        setVariety: (value) => {
          globalPrefs.value.promptOptions = {
            ...(globalPrefs.value.promptOptions || {}),
            variety: value,
          }
        },
      })
    }
    case 'set_choice': {
      return runSetChoice(args, promptProgram)
    }
    case 'set_slot': {
      return await runSetSlot(args, promptProgram, {
        slotKind: (s) => aiPromptEditorRef.value?.slotKind(s) ?? Promise.resolve(null),
        varySlot: (s, kind) => aiPromptEditorRef.value?.varySlot(s, kind) ?? false,
        refreshSlot: async ({ id, n, words, rewritten, waitForFilters }) => {
          await nextTick()
          const expectedPrompt = (globalPrefs.value.prompt || '').trim()
          const inputsMatch = () => (globalPrefs.value.prompt || '').trim() === expectedPrompt
            && (rewritten || promptProgram.states.value[id]?.mode === 'kind')
          if (!inputsMatch()) return null
          const ok = await promptProgram.prepare()
          if (!ok || !inputsMatch()) return null
          // Match strictly by ordinal + words (never slotFor's unique-words fallback) and only when ready.
          const locate = () => {
            if (!inputsMatch() || promptProgram.status.value !== 'ready') return null
            return promptProgram.slots.value.find(
              s => s.n === n && s.words === words && (rewritten || s.id === id),
            ) ?? null
          }
          const refreshPools = async () => {
            await nextTick()
            if (inputsMatch() && promptProgram.status.value === 'ready') await promptProgram.fetchPools()
          }
          const readyForReturn = (s: ReturnType<typeof locate>) => {
            if (!s) return false
            if (!waitForFilters) return true
            if (s.state === 'as_written') return true
            if (s.state === 'reading') return false
            if (s.kind !== 'person' || promptProgram.modeOf(s.id) === 'one') return true
            const pool = promptProgram.poolOf(s.id)
            return (!!pool?.person && !pool.person_pending) || pool?.state === 'as_written'
          }
          const settled = (s: ReturnType<typeof locate>) => {
            if (!s || s.state === 'reading' || promptProgram.program.value?.working) return false
            const pool = promptProgram.poolOf(s.id)
            return !pool?.person_pending
          }
          await refreshPools()
          let s = locate()
          if (readyForReturn(s) || settled(s)) return s!.id
          const deadline = Date.now() + 8000
          while (Date.now() < deadline) {
            await new Promise(resolve => setTimeout(resolve, 250))
            if (!inputsMatch()) return null
            if (promptProgram.status.value === 'ready') {
              await promptProgram.lookup()
              await refreshPools()
            } else if (promptProgram.status.value === 'stale') {
              await promptProgram.prepare()
              await refreshPools()
            } else if (promptProgram.status.value === 'error' || promptProgram.status.value === 'off') {
              break
            }
            s = locate()
            if (readyForReturn(s) || settled(s)) return s!.id
          }
          return locate()?.id ?? null
        },
      })
    }
    case 'remove_slot_variant': {
      return await runRemoveSlotVariant(args, promptProgram)
    }

    // ── Per-tool Instructions ──
    // Mirror the set_prompt / edit_prompt pair: whole-blob set + exact
    // search/replace. Rides globalPrefs and auto-persists via the debounced
    // tool-state watcher (and into a preset when saved).
    case 'set_instructions': {
      globalPrefs.value.agentInstructions = String(args.content ?? '')
      return 'ok'
    }
    case 'edit_instructions': {
      const oldStr = String(args.old_string ?? '')
      const newStr = String(args.new_string ?? '')
      const current = globalPrefs.value.agentInstructions || ''
      // Empty old_string = "add this" — append (covers the first write to an
      // empty note, which the agent does via edit_* rather than set_*).
      if (!oldStr) {
        globalPrefs.value.agentInstructions = current ? `${current}\n${newStr}` : newStr
        return 'ok'
      }
      if (!current.includes(oldStr)) {
        return `old_string not found in Instructions. Current Instructions: ${JSON.stringify(current)}`
      }
      globalPrefs.value.agentInstructions = args.replace_all
        ? current.split(oldStr).join(newStr)
        : current.replace(oldStr, newStr)
      return 'ok'
    }

    // ── Actions (Tier 2) ──
    case 'generate': {
      if (!canSubmit.value) return 'Cannot generate: required inputs are missing.'
      // Optional one-off count — queues N for this run only, without touching the
      // persistent batch size. Absent/invalid falls back to the current batchSize.
      const rawCount = args.count != null ? Math.round(Number(args.count)) : NaN
      const countOverride = Number.isNaN(rawCount) ? undefined : Math.min(8, Math.max(1, rawCount))
      const rawDrawSeed = args.draw_seed != null ? Math.round(Number(args.draw_seed)) : NaN
      await submitJob({
        ...(countOverride != null ? { countOverride } : {}),
        ...(Number.isNaN(rawDrawSeed) || rawDrawSeed < 0 ? {} : { programDrawSeed: rawDrawSeed }),
      })
      const n = countOverride ?? Math.min(8, Math.max(1, uiState.value.batchSize ?? 1))
      return n === 1 ? 'Generation submitted.' : `Submitted ${n} generations.`
    }
    case 'start_forever_mode': {
      if (args.concurrency != null) {
        setForeverConcurrency(Math.max(1, Math.round(Number(args.concurrency))))
      }
      await startForeverMode(foreverConcurrencySetting.value)
      return `Started forever mode (concurrency ${foreverConcurrency.value}).`
    }
    case 'stop_forever_mode': {
      await stopForeverMode()
      return 'Stopped forever mode.'
    }

    // ── Presets ──
    case 'apply_preset': {
      const want = String(args.preset ?? '').trim()
      if (!want) return 'Error: preset name or id is required.'
      if (!agentPresets.value.length) await refreshAgentPresets()
      const wantLower = want.toLowerCase()
      let preset = agentPresets.value.find((p: any) => String(p.id) === want)
        || agentPresets.value.find((p: any) => (p.name || '').toLowerCase() === wantLower)
        || agentPresets.value.find((p: any) => (p.name || '').toLowerCase().includes(wantLower))
      if (!preset) {
        const names = agentPresets.value.map((p: any) => p.name).join(', ')
        return `No preset matching "${want}".${names ? ` Available: ${names}.` : ' There are no saved presets.'}`
      }
      handlePresetSelect(preset)
      editor?.setPromptText?.(globalPrefs.value.prompt || '')
      return `Applied preset "${preset.name}".`
    }
    case 'save_preset': {
      const pname = String(args.name ?? '').trim()
      if (!pname) return 'Error: a name is required.'
      const id = tool.value?.full_tool_id
      if (!id) return 'Error: no active tool.'
      try {
        const preset = await agentSaveAsPreset(pname, id, getCurrentState() as any)
        handlePresetSaved(preset)
        await refreshAgentPresets()
        return `Saved preset "${pname}".`
      } catch (e: any) {
        return `Error saving preset: ${e?.response?.data?.detail || e?.message || 'failed'}`
      }
    }
    case 'reset_to_defaults': {
      handleResetToDefaults()
      editor?.setPromptText?.(globalPrefs.value.prompt || '')
      return 'Reset all settings to tool defaults.'
    }

    // ── Reading the editor again mid-turn (changes nothing) ──
    case 'read_editor':
      return JSON.stringify(getStateContext())

    // ── History (clicks the Undo/Redo buttons) ──
    case 'undo': {
      if (!undo.canUndo.value) return 'Nothing to undo.'
      undo.undo()
      return 'Undid the last change.'
    }
    case 'redo': {
      if (!undo.canRedo.value) return 'Nothing to redo.'
      undo.redo()
      return 'Redid the change.'
    }

    default:
      return `Unknown tool "${name}".`
  }
}

// Snapshot for undo lazily — once per run, before the first MUTATING tool — so
// non-mutating tools (undo/redo/search/generate) behave like the buttons and
// don't create spurious undo entries or clear the redo stack.
// Instructions live outside the undo snapshot — durable per-tool scaffolding,
// like the LoRA pool — so writing them shouldn't create an undo entry or clear
// the redo stack.
const AGENT_NON_MUTATING_TOOLS = new Set([
  'undo', 'redo', 'search_loras', 'read_editor', 'generate', 'start_forever_mode', 'stop_forever_mode',
  'set_instructions', 'edit_instructions',
  // Batch size lives in uiState, outside the undo snapshot — like forever mode
  // and the LoRA pool — so writing it shouldn't create an undo entry.
  'set_batch_size',
])
let agentRunSnapshotTaken = false

// The assistant's conversation is this tab's own chat on the server (kind `tool_screen`),
// separate from the tab's headless `fluent` prompt-session chat, both keyed by promptAgentScopeKey.
const promptMiniAgent = usePromptMiniAgent({
  getStateContext,
  runTool,
  getProjectId: () => projectScopeId.value,
  getScopeKey: () => promptAgentScopeKey,
  getProfileId: () => promptAgentProfileId,
  socket: useWebSocket(),
  onRunStart: () => { agentRunSnapshotTaken = false },
  onBeforeTool: (name: string) => {
    if (!agentRunSnapshotTaken && !AGENT_NON_MUTATING_TOOLS.has(name)) {
      undo.snapshot()
      agentRunSnapshotTaken = true
    }
  },
})

const promptEditorAgent: PromptEditorAgent = {
  send: promptMiniAgent.send,
  running: promptMiniAgent.running,
  error: promptMiniAgent.error,
  lastReply: promptMiniAgent.lastReply,
  errorCode: promptMiniAgent.errorCode,
  unsent: promptMiniAgent.unsent,
  messages: promptMiniAgent.messages,
  clearHistory: promptMiniAgent.clearHistory,
  stop: promptMiniAgent.stop,
  snapshot: undo.snapshot,
  undo: undo.undo,
  redo: undo.redo,
  canUndo: undo.canUndo,
  canRedo: undo.canRedo,
}
provide(PROMPT_EDITOR_AGENT_KEY, promptEditorAgent)

// Unified Developer Mode LLM Debug Panel (Fluent, ToolView Agent, Prompt Improver)
const llmDebugOpen = ref(false)
const llmDebugTab = ref<LlmDebugTab>('fluent')
function openToolLlmDebug(tab?: LlmDebugTab) {
  if (!devModeRef.value) return
  if (tab) llmDebugTab.value = tab
  llmDebugOpen.value = true
}
watch(devModeRef, (on) => {
  if (!on) llmDebugOpen.value = false
})

// WebSocket handling
const { on: onWebSocketEvent, send: sendWebSocketMessage, connected: wsConnected } = useWebSocket()

watch(wsConnected, async (isConnected, wasConnected) => {
  if (!isConnected && wasConnected) {
    foreverModeSessionId.value++
    workRequestQueue.value = []
    // On disconnect, clear forever mode batch tracking to prevent stalls
    // (if backend crashes mid-batch, the batch_completed event never fires)
    foreverModeActiveBatchId.value = null
    foreverModePendingBatchCompletion.value = null
    foreverModeBatchSubmitInFlight.value = false
  }

  if (isConnected && tool.value) {
    sendWebSocketMessage('register_generator_instance', {
      generator_instance_id: generatorInstanceId
    })

    // On reconnect, resync job state from backend to clear phantom jobs
    if (wasConnected === false) {
      await jobsManager?.loadJobs()
    }

    // Re-register forever mode on reconnect. Retries with capped backoff
    // rather than giving up after a fixed count - a backend restart (nodemon
    // picking up a file change, DB migrations running at startup) can easily
    // take longer than a few seconds to have its HTTP routes back up, and a
    // silent permanent give-up here leaves the UI showing forever mode "on"
    // while the server has no idea it exists - jobs then queue forever with
    // nothing to dispatch them, and nothing else will ever retry.
    if (wasConnected === false && uiState.value.generateForeverMode) {
      void reregisterForeverModeWithRetry()
    }
  }
  // If we had an error and connection is restored, retry loading
  if (isConnected && wasConnected === false && error.value) {
    error.value = null
    await loadTool(true)
  }
}, { immediate: true })

watch(toolAvailability, (availability) => {
  if (availability === 'available') {
    stopAvailabilityPolling()
    return
  }
  startAvailabilityPolling()
})

type ForeverWorkRequest = {
  backendName: string
  sessionId: number
  reserved: boolean
  reservationId?: string
}

// Queue of pending work requests, preserving the backend reservation each came from.
const workRequestQueue = ref<ForeverWorkRequest[]>([])
const processingWorkQueue = ref(false)
const foreverModeSessionId = ref(0)

// Track active batch in forever mode (batches run sequentially, not in parallel)
const foreverModeActiveBatchId = ref<string | null>(null)
const foreverModePendingBatchCompletion = ref<any | null>(null)
const foreverModeBatchSubmitInFlight = ref(false)

// Track consecutive failures to auto-disable forever mode
const consecutiveFailures = ref(0)
const MAX_CONSECUTIVE_FAILURES = 3

// Check if current inputs are in batch mode (have a set)
function isInBatchMode(): boolean {
  if (globalPrefs.value.batchMode) return true
  const inputImages = globalPrefs.value.inputImages || []
  return inputImages.some((img: any) => img.isSet)
}

function isForeverBatchBlocked(): boolean {
  return !!foreverModeActiveBatchId.value || foreverModeBatchSubmitInFlight.value
}

function declineWorkRequest(backendName: string, reservationId?: string) {
  sendWebSocketMessage('generation_decline_work', {
    generator_instance_id: generatorInstanceId,
    backend_name: backendName,
    reservation_id: reservationId,
  })
}

async function handleWorkRequest(data: any) {
  if (!tool.value || data.generator_instance_id !== generatorInstanceId) {
    return
  }
  if (!uiState.value.generateForeverMode || !canSubmit.value) {
    declineWorkRequest(data.backend_name, data.reservation_id)
    return
  }

  // In batch mode, ignore work requests if a batch is already running
  // (batches should run sequentially, parallelization happens within the batch)
  if (isInBatchMode() && isForeverBatchBlocked()) {
    console.log('[Forever Mode] Ignoring work request - batch already in progress')
    declineWorkRequest(data.backend_name, data.reservation_id)
    return
  }

  // Queue this work request
  workRequestQueue.value.push({
    backendName: data.backend_name,
    sessionId: foreverModeSessionId.value,
    reserved: true,
    reservationId: data.reservation_id,
  })

  // Process queue if not already processing
  if (!processingWorkQueue.value) {
    await processWorkQueue()
  }
}

async function processWorkQueue() {
  if (processingWorkQueue.value) return
  processingWorkQueue.value = true

  try {
    while (workRequestQueue.value.length > 0 && uiState.value.generateForeverMode && canSubmit.value) {
      // In batch mode, only process if no batch is active
      if (isInBatchMode() && isForeverBatchBlocked()) {
        console.log('[Forever Mode] Waiting for current batch to complete')
        break
      }

      const request = workRequestQueue.value.shift()
      if (!request) continue
      if (request.sessionId !== foreverModeSessionId.value) {
        continue
      }
      modelParams.value.seed = generateRandomSeed()
      const result = await submitJob({
        foreverBackendName: request.backendName,
        foreverSessionId: request.sessionId,
        foreverReserved: request.reserved,
        foreverReservationId: request.reservationId,
      })
      if (!result.submitted && result.declineReservation) {
        declineWorkRequest(request.backendName, request.reservationId)
        if (isForeverSubmissionCurrent({ foreverSessionId: request.sessionId })) {
          void recordForeverFailure()
        }
      }

      // In batch mode, stop after submitting one batch - wait for completion
      if (isInBatchMode()) {
        break
      }
    }
  } finally {
    // Decline any remaining queued work requests that won't be processed
    if (workRequestQueue.value.length > 0 && tool.value) {
      const remaining = workRequestQueue.value.splice(0)
      for (const request of remaining) {
        if (request.reserved && request.sessionId === foreverModeSessionId.value) {
          declineWorkRequest(request.backendName, request.reservationId)
        }
      }
    }
    processingWorkQueue.value = false
  }
}

// Forever mode failure tracking
async function recordForeverFailure() {
  if (!uiState.value.generateForeverMode) return

  consecutiveFailures.value++

  if (consecutiveFailures.value >= MAX_CONSECUTIVE_FAILURES) {
    consecutiveFailures.value = 0
    await stopForeverMode()
  }
}

async function handleForeverModeJobCompleted(data: any) {
  // Only track jobs from this generator instance
  if (data.generator_instance_id !== generatorInstanceId) return
  // Reset failure counter on success
  consecutiveFailures.value = 0

  // Check idle limit for auto-stop
  if (uiState.value.generateForeverMode && foreverIdleLimit.value > 0) {
    foreverModeIdleCount.value++
    if (foreverModeIdleCount.value >= foreverIdleLimit.value) {
      await stopForeverModeAtLimit()
    }
  }
}

async function handleForeverModeJobFailed(data: any) {
  // Only track jobs from this generator instance
  if (data.generator_instance_id !== generatorInstanceId) return
  if (!uiState.value.generateForeverMode) return

  await recordForeverFailure()
}

async function handleForeverModeBatchCompleted(data: any) {
  // Check if this is our active batch
  if (data.batch_id !== foreverModeActiveBatchId.value) return
  foreverModePendingBatchCompletion.value = data
  await nextTick()
  await maybeResumeForeverModeBatch()
}

function batchHasActivePostprocessing(batchId: string): boolean {
  const batch = jobsManager?.batchJobs.value?.[batchId]
  if (!batch) return false
  const jobIds = new Set((batch.jobs || []).map((job: any) => job.id))
  if (jobIds.size === 0) return false
  return (jobsManager?.activeChainRuns.value || []).some((run: any) =>
    run.job_id != null && jobIds.has(run.job_id)
  )
}

async function maybeResumeForeverModeBatch() {
  const data = foreverModePendingBatchCompletion.value
  if (!data || data.batch_id !== foreverModeActiveBatchId.value) return
  if (batchHasActivePostprocessing(data.batch_id)) {
    console.log(`[Forever Mode] Batch ${data.batch_id} waiting for post-processing`)
    return
  }
  foreverModePendingBatchCompletion.value = null

  console.log(`[Forever Mode] Batch ${data.batch_id} completed, resuming queue`)

  // Clear active batch
  foreverModeActiveBatchId.value = null

  // Reset failure counter (batch completed = success)
  consecutiveFailures.value = 0

  // Check idle limit for auto-stop
  if (uiState.value.generateForeverMode && foreverIdleLimit.value > 0) {
    foreverModeIdleCount.value++
    if (foreverModeIdleCount.value >= foreverIdleLimit.value) {
      await stopForeverModeAtLimit()
      return
    }
  }

  // Queue another work request to continue forever mode
  if (uiState.value.generateForeverMode && canSubmit.value) {
    workRequestQueue.value.push({
      backendName: tool.value.generator,
      sessionId: foreverModeSessionId.value,
      reserved: false,
    })
    if (!processingWorkQueue.value) {
      await processWorkQueue()
    }
  }
}

watch(
  () => jobsManager?.activeChainRuns.value.map((run: any) => `${run.id}:${run.status}:${run.job_id}`).join('|') || '',
  () => { void maybeResumeForeverModeBatch() }
)

// Job event handlers
function handleJobClick(job: any) {
  if (job.status === 'completed') {
    // If clicking on a set (batch output), open slideshow of just that set
    if (job.is_set && job.result_media_id) {
      openSingleImageSlideshow(job.result_media_id)
    } else {
      openSlideshow(job)
    }
  } else if (job.status === 'failed') {
    showJobError(job)
  }
}

// Provider-order ids for the slideshow's arrival pinning. The slideshow diffs
// successive values, so this must be the same list (same order) the page
// provider serves.
const slideshowLiveItemIds = computed(() =>
  jobsManager ? jobsManager.sortedCompletedJobs.value.map((job: any) => job.id) : null
)

async function openSlideshow(job: any) {
  if (!job.result_media_id || !jobsManager) return

  const index = jobsManager.sortedCompletedJobs.value.findIndex((j: any) => j.id === job.id)
  if (index === -1) return

  // Freshen the older-than-window history count so the slideshow's total covers
  // the full backend history from the first frame, not just the capped window.
  void jobsManager.refreshCompletedHistoryCount()

  enterSlideshow({
    totalCount: jobsManager.slideshowCompletedTotal.value,
    startIndex: index,
    pageProvider: jobsManager.fetchGeneratedImages,
    randomized: false,
    randomSeed: null,
    autoAdvanceOnNew: true
  })
}

async function openSingleImageSlideshow(mediaId: number) {
  const singleImageProvider = async (pageNumber: number, pageSize: number) => {
    if (pageNumber > 0) return []
    try {
      const item = await getMediaItem(mediaId, { includeTrashed: true })
      return [item]
    } catch (error) {
      return [{ id: mediaId, file_hash: null, _placeholder: true }]
    }
  }

  enterSlideshow({
    totalCount: 1,
    startIndex: 0,
    pageProvider: singleImageProvider,
    randomized: false,
    randomSeed: null,
    autoAdvanceOnNew: false
  })
}

async function openMediaBatchSlideshow(mediaIds: number[]) {
  const ids = [...mediaIds]
  if (ids.length === 0) return

  const batchProvider = async (pageNumber: number, pageSize: number) => {
    const start = pageNumber * pageSize
    const pageIds = ids.slice(start, start + pageSize)
    return Promise.all(pageIds.map(async (mediaId) => {
      try {
        return await getMediaItem(mediaId, { includeTrashed: true })
      } catch (error) {
        return { id: mediaId, file_hash: null, _placeholder: true }
      }
    }))
  }

  enterSlideshow({
    totalCount: ids.length,
    startIndex: 0,
    pageProvider: batchProvider,
    randomized: false,
    randomSeed: null,
    autoAdvanceOnNew: false
  })
}

async function handleToggleMarker({ mediaId, assetId, marker }: { mediaId: number, assetId?: number, marker: any }) {
  await jobsManager?.toggleMarker(mediaId, assetId, marker)
}

function handleMediaLoadError(mediaId: number) {
  jobsManager?.handleMediaLoadError(mediaId)
}

function showJobError(job: any) {
  errorModalJob.value = job
  showErrorModal.value = true
}

function closeErrorModal() {
  showErrorModal.value = false
  errorModalJob.value = null
}

function showJobInfo(job: any) {
  infoModalJobId.value = job.id
  showInfoModal.value = true
}

function closeInfoModal() {
  showInfoModal.value = false
  infoModalJobId.value = null
}

async function handleErrorModalRetry(jobId: number) {
  if (await retryJob(jobId)) closeErrorModal()
}

async function handleErrorModalDismiss(jobId: number) {
  if (await dismissJob(jobId)) closeErrorModal()
}

async function dismissJob(jobId: number) {
  return await jobsManager?.dismissJob(jobId)
}

async function retryJob(jobId: number) {
  return await jobsManager?.retryJob(jobId)
}

async function cancelJob(jobId: number | string) {
  if (typeof jobId === 'string' && jobId.startsWith('pending-')) {
    jobsManager?.cancelPendingJob(jobId)
  } else {
    await jobsManager?.cancelJob(jobId as number)
  }
}

async function cancelAndDismissBatch(batchId: string) {
  await jobsManager?.cancelAndDismissBatch(batchId)
}

function dismissBatch(batchId: string) {
  jobsManager?.dismissBatch(batchId)
}

async function clearQueue() {
  await jobsManager?.cancelAllQueued()
}

function setImageMode(mode: string) {
  uiState.value.imageMode = mode
}

// Keyboard shortcuts
function handleKeyDown(event: KeyboardEvent) {
  const modifierKey = isMac.value ? event.metaKey : event.ctrlKey
  if (modifierKey && event.key === 'Enter') {
    event.preventDefault()
    event.stopPropagation()
    // Even when nothing can run yet, the prompt is done.
    preparePromptNow()
    if (event.shiftKey) {
      // Cmd/Ctrl+Shift+Enter: toggle forever mode
      if (uiState.value.generateForeverMode) {
        stopForeverMode()
      } else {
        startForeverMode(foreverConcurrencySetting.value)
      }
    } else if (canSubmit.value) {
      submitJob()
    }
  }
}

// Watch for loadInput query param (when navigating from "Send to Tool")
// Uses timestamp value to force detection even when already on this route
watch(() => route.query.loadInput, (newValue, oldValue) => {
  if (newValue && tool.value && !isInitialLoading.value && isMyToolRoute()) {
    // Close slideshow if open so user sees the new input
    if (slideshowState.active) {
      exitSlideshow()
    }
    loadPendingInput()
  }
}, { immediate: false })

// Watch for loadGeneration query param (when navigating from "Generate more like this" or "View in Tool")
// Uses timestamp value to force detection even when already on this route (similar to loadInput)
watch(() => route.query.loadGeneration, (newValue) => {
  if (newValue && tool.value && isMyToolRoute()) {
    // Reset the flag so we can load the new config (important for KeepAlive'd components)
    pendingGenerationApplied.value = false
    // Close slideshow if open
    if (slideshowState.active) {
      exitSlideshow()
    }
    loadPendingGeneration()
  }
}, { immediate: false })

// Watch for preset_id query param (global search preset results, KeepAlive'd instances)
watch(() => route.query.preset_id, (newValue) => {
  if (newValue && tool.value && isMyToolRoute()) {
    loadPresetFromQuery()
  }
}, { immediate: false })

// Watch for remixFrom query param (also supports legacy inspireFrom/loadFromMedia)
watch(
  () => route.query.remixFrom || route.query.inspireFrom || route.query.loadFromMedia,
  (mediaId) => {
    // IMPORTANT: Only load if this watcher is for the CURRENT route's exact
    // instance — during navigation, watchers on the OLD page can fire before
    // deactivation, and sibling instances of the same tool stay live.
    if (mediaId && tool.value && isMyToolRoute()) {
      if (slideshowState.active) {
        exitSlideshow()
      }
      loadRemix(mediaId as string)
    }
  },
  { immediate: false }
)

// Profile change handlers to prevent state leakage between profiles
function handleProfileWillChange() {
  flushPendingSaves()  // save pending changes to OLD profile's storage
}

function handleFlushToolInstanceState(event: Event) {
  const tabId = (event as CustomEvent<{ tabId?: string }>).detail?.tabId
  if (!ownTab.value || tabId !== ownTab.value.id) return
  flushPendingSaves()
  flushGenerationPreferenceSaves()
}

// A cold reload tears down the page before the 500 ms persistence debounce can
// fire. pagehide is synchronous and also covers reloads on WebKit/Tauri, so
// commit the current working state while localStorage is still available.
function handlePageHide() {
  flushPendingSaves()
  flushGenerationPreferenceSaves()
}

async function handleProfileChanged() {
  stopWatching()  // stop watchers to prevent stale saves during reinit
  await whenWorkspaceReady()
  await loadTool(true)  // force reload from API + reinitialize state + restart watchers
}

onMounted(async () => {
  // Under KeepAlive onActivated claims too; this covers a mount outside it.
  claimCompactHeader(compactHeaderToken)
  console.log('[ToolView onMounted] Starting', { queryKeys: Object.keys(route.query) })
  await whenWorkspaceReady()
  if (viewDisposed) return
  await loadTool()
  if (viewDisposed) return
  console.log('[ToolView onMounted] loadTool completed')

  // Listen for profile changes
  window.addEventListener('profile-will-change', handleProfileWillChange)
  window.addEventListener('profile-changed', handleProfileChanged)
  window.addEventListener('stimma:flush-tool-instance-state', handleFlushToolInstanceState)
  window.addEventListener('pagehide', handlePageHide)

  function handleToolMediaRemovedWs(data: any) {
    if (!data) return
    const currentProfile = getCurrentProfileId()
    if (data.profile_id && data.profile_id !== currentProfile) return
    const ids = extractDeletionIds(data)
    if (!ids.mediaIds.length && !ids.assetIds.length) return

    // Evict from globalPrefs (inputImages, inpaintRefImages, inputVideos, inputAudios) and persist
    const prefsResult = evictDeletedMedia(ids)
    // Evict from ToolView-local refs (videoImages, remixSource, dismissedRemix)
    const localResult = evictDeletedMediaFromToolState(
      {
        globalPrefs: {},
        videoImages,
        remixSource,
        dismissedRemix,
      },
      ids,
    )

    // Purge associated mask blob if the inpaint source image (slot 0) was removed
    if (prefsResult.inpaintSourceRemoved) {
      if (maskPersistTimeout) {
        clearTimeout(maskPersistTimeout)
        maskPersistTimeout = null
      }
      maskDataUrl.value = null
      hadMaskInSession.value = false
      const maskKey = maskStorageKey.value
      if (maskKey) {
        deleteBlob(maskKey).catch(() => { /* ignore */ })
      }
    }

    // Purge associated paint layer blobs for removed or shifted slots
    if (prefsResult.removedInputImageIndices.length > 0) {
      for (const idx of Object.keys(paintPersistTimeouts)) {
        clearTimeout(paintPersistTimeouts[Number(idx)])
        delete paintPersistTimeouts[Number(idx)]
      }
      for (let i = prefsResult.survivingInputImageCount; i < prefsResult.previousInputImageCount; i++) {
        const key = getPaintStorageKey(i)
        if (key) deleteBlob(key).catch(() => { /* ignore */ })
      }
      const surviving = globalPrefs.value.inputImages || []
      for (let i = 0; i < surviving.length; i++) {
        const key = getPaintStorageKey(i)
        if (!key) continue
        const img = surviving[i]
        const imagePath = img?._originalPath || img?.path
        if (img?._paintLayerDataUrl && imagePath) {
          putBlob(key, { paint: img._paintLayerDataUrl, imagePath }).catch(() => { /* ignore */ })
        } else {
          deleteBlob(key).catch(() => { /* ignore */ })
        }
      }
    }

    if (localResult.changed && tool.value) {
      syncedStorage.setItem(getVideoImagesKey(tool.value.full_tool_id), JSON.stringify(videoImages))
      if (!remixSource.value) {
        syncedStorage.removeItem(getRemixKey(tool.value.full_tool_id))
      }
    }
  }

  // Register WebSocket event handlers. The handler registry is a module-level
  // singleton that survives HMR, so we must hold the unsubscribers and tear
  // them down on unmount or stale handlers accumulate across reloads.
  foreverModeUnsubscribers = [
    onEditorSaved(onSavedEdit),
    onWebSocketEvent('asset_current_revision_changed', (data: any) => {
      const id = Number(data?.asset_id)
      if (id) saveAsVersion.assetChanged(id)
      if (data?.previous_media_id && data.media_id) {
        onSavedEdit({ previousMediaId: data.previous_media_id, mediaId: data.media_id })
      }
    }),
    onWebSocketEvent('generation_request_work', handleWorkRequest),
    onWebSocketEvent('generation_job_completed', handleForeverModeJobCompleted),
    onWebSocketEvent('generation_job_failed', handleForeverModeJobFailed),
    onWebSocketEvent('batch_completed', handleForeverModeBatchCompleted),
    onWebSocketEvent('generation_prompt_stage', handlePromptStage),
    onWebSocketEvent('media_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('media_bulk_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('media_permanently_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('asset_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('asset_trashed', handleToolMediaRemovedWs),
    onWebSocketEvent('assets_trashed', handleToolMediaRemovedWs),
    onWebSocketEvent('asset_identity_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('asset_identities_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('asset_permanently_deleted', handleToolMediaRemovedWs),
    onWebSocketEvent('assets_permanently_deleted', handleToolMediaRemovedWs),
  ]

  // Subscribe to provider status changes for reactive availability updates
  unsubscribeFromProviderChanges = subscribeToProviderChanges(async () => {
    // Reload tool to get updated availability status
    if (tool.value) {
      try {
        const providerTool = await getProviderTool(tool.value.full_tool_id)
        tool.value = buildToolWithState(providerTool, tool.value.state || {})
        // A reconnect can change the provider's limit, which Auto follows.
        void refreshProviderMaxConcurrent()
      } catch (e) {
        // Tool may no longer exist
        console.warn('Failed to refresh tool availability:', e)
      }
    }
  })

  // Register with WebSocket now that tool is loaded
  if (tool.value && wsConnected.value) {
    sendWebSocketMessage('register_generator_instance', {
      generator_instance_id: generatorInstanceId
    })
  }

  if (tool.value && uiState.value.generateForeverMode) {
    try {
      await axios.post(`${API_BASE}/generate/forever/register`, null, {
        params: {
          generator_instance_id: generatorInstanceId,
          backend_name: tool.value.generator,
          max_concurrency: foreverConcurrency.value,
          tool_id: tool.value.full_tool_id
        }
      })
    } catch (err) {
      console.error('Failed to re-register forever mode:', err)
    }
  }

  // Dev-only: resume generate-forever if an HMR swap interrupted an active
  // session (see the matching dispose-side stash in onUnmounted).
  if (import.meta.hot && import.meta.hot.data.resumeForeverMode && tool.value) {
    const concurrency = import.meta.hot.data.resumeForeverConcurrency ?? foreverConcurrencySetting.value
    import.meta.hot.data.resumeForeverMode = false
    import.meta.hot.data.resumeForeverConcurrency = undefined
    await startForeverMode(concurrency)
  }
})

// Use onActivated/onDeactivated for keyboard handler since this component is in KeepAlive
onActivated(() => {
  console.log('[ToolView onActivated] Component reactivated', { queryKeys: Object.keys(route.query) })
  stageViewActive.value = true
  void promptProgram.lookup()  // back in front: read the prompt if it isn't yet
  claimCompactHeader(compactHeaderToken)
  window.addEventListener('keydown', handleKeyDown)
  syncStageVideoPlayback()
  if (tool.value?.availability !== 'available') {
    startAvailabilityPolling()
  }
})

onDeactivated(() => {
  stageViewActive.value = false
  releaseCompactHeader(compactHeaderToken)
  syncStageVideoPlayback()
  window.removeEventListener('keydown', handleKeyDown)
  // Tool views are KeepAlive'd, so deactivation does not reach onUnmounted.
  // Do not let unavailable tools in background tabs keep polling forever.
  stopAvailabilityPolling()
})

onUnmounted(async () => {
  viewDisposed = true
  releaseCompactHeader(compactHeaderToken)
  foreverModeSessionId.value++
  workRequestQueue.value = []
  foreverModeBatchSubmitInFlight.value = false
  setInstanceForeverMode(generatorInstanceId, false)
  void updateGeneratingKeepAwake(false)

  // Clean up profile change listeners
  window.removeEventListener('profile-will-change', handleProfileWillChange)
  window.removeEventListener('profile-changed', handleProfileChanged)
  window.removeEventListener('stimma:flush-tool-instance-state', handleFlushToolInstanceState)
  window.removeEventListener('pagehide', handlePageHide)
  flushPendingSaves()
  flushGenerationPreferenceSaves()
  stopWatching()

  jobsManager?.cleanup()

  // Unsubscribe forever-mode WebSocket handlers so they don't outlive the
  // component (singleton registry persists across navigation and HMR).
  foreverModeUnsubscribers.forEach(unsub => unsub())
  foreverModeUnsubscribers = []

  // Clean up provider status subscription
  if (unsubscribeFromProviderChanges) {
    unsubscribeFromProviderChanges()
    unsubscribeFromProviderChanges = null
  }

  // Dev-only: bridge active forever mode across HMR so background agent edits
  // don't silently kill an in-progress generate-forever session. import.meta.hot
  // is undefined in prod and import.meta.hot.data is wiped on a true page reload,
  // so this never resumes after a cold reload — only across an HMR swap.
  if (import.meta.hot && tool.value && uiState.value.generateForeverMode) {
    import.meta.hot.data.resumeForeverMode = true
    import.meta.hot.data.resumeForeverConcurrency = foreverConcurrencySetting.value
  }

  if (tool.value && uiState.value.generateForeverMode) {
    try {
      await axios.post(`${API_BASE}/generate/forever/unregister`, null, {
        params: {
          generator_instance_id: generatorInstanceId,
          backend_name: tool.value.generator,
          tool_id: tool.value.full_tool_id
        }
      })
    } catch (err) {
      console.error('Failed to unregister forever mode:', err)
    }
  }

  stopAvailabilityPolling()
  if (loadRetryTimeout) {
    clearTimeout(loadRetryTimeout)
    loadRetryTimeout = null
  }

  window.removeEventListener('keydown', handleKeyDown)
})

// Compact header title follows the tool (cleared per route by App.vue); the
// provider is the subtitle, as the desktop header carries it beside the name.
watch(() => [tool.value?.name, providerDisplayName.value, isStimmaCloudTool.value] as const, ([name, provider, cloud]) => {
  if (name) setCompactTitle(name, cloud ? STIMMA_TOOL_PROVIDER_DISPLAY_NAME : provider, null, cloud)
}, { immediate: true })
</script>
