<template>
  <div class="flex flex-col h-full bg-base relative">
    <SlideshowMode
      v-if="slideshowState.active"
      :total-count="slideshowState.totalCount"
      :start-index="slideshowState.startIndex"
      :media-list="slideshowState.mediaList"
      :page-provider="slideshowState.pageProvider"
      :inline="true"
      :context-key="slideshowApprovalKey"
      @close="exitSlideshow"
      @update:current-media-id="updateCurrentMediaId"
    >
      <!-- A candidate's approval, at the end of the bar. -->
      <template #context="{ part, matte, compact }">
        <template v-if="part === 'end' && slideshowApprovalContext">
          <template v-if="slideshowApprovalContext.state === 'awaiting'">
            <SlideshowBarButton title="Approve (↑ or W)" on :matte="matte" :compact="compact" @click="onSlideshowApprove">
              <CheckIcon class="w-icon-canvas h-icon-canvas" />
            </SlideshowBarButton>
            <SlideshowBarButton title="Replace: regenerate this candidate (↓ or S)" :matte="matte" :compact="compact" @click="onSlideshowReject">
              <ArrowPathIcon class="w-icon-canvas h-icon-canvas" />
            </SlideshowBarButton>
          </template>
          <SlideshowBarButton v-else-if="slideshowApprovalContext.state === 'approved'" title="Approved · click to unapprove (↓ or S)" tone="text-blue-400" :compact="compact" @click="onSlideshowUnapprove">
            <CheckCircleIcon class="w-icon-canvas h-icon-canvas" />
          </SlideshowBarButton>
          <span v-else-if="slideshowApprovalContext.state === 'failed'" class="flex items-center justify-center p-1.5 text-red-400" :class="compact ? 'h-11 min-w-11' : ''" title="Approval failed">
            <ExclamationCircleIcon class="w-icon-canvas h-icon-canvas" />
          </span>
        </template>
      </template>
    </SlideshowMode>
    <Sheet :show="moveProjectOpen" title="Move to project" @close="moveProjectOpen = false">
      <ProjectPickerSubmenu v-if="moveProjectOpen" mode="move" :current-project-id="flow?.project_id" @select="moveToProject" />
    </Sheet>
    <RenameSheet :show="renameOpen" :name="flow?.name || ''" label="Rename flow" @close="renameOpen = false" @save="renameFlow" />

    <Modal :show="showCodeIntroModal" size="md" @close="dismissCodeIntro">
      <template #header>
        <div class="flex items-center gap-3">
          <div class="flex h-9 w-9 flex-shrink-0 items-center justify-center rounded-md bg-accent/15 border border-accent/50">
            <BoltIcon class="h-icon-nav w-icon-nav text-accent" />
          </div>
          <div class="min-w-0">
            <h2 class="text-lg font-semibold text-content">You can skip the code</h2>
            <p class="mt-0.5 text-xs text-content-muted">Most flow work happens in Steps and Workflow.</p>
          </div>
        </div>
      </template>

      <div class="px-6 py-5 text-sm leading-relaxed text-content-secondary space-y-3">
        <p>
          Use the Steps and Workflow tabs to build, run, and adjust your flow. That is the friendly way to work with flows.
        </p>
        <p>
          The Code tab is just here in case you ever want to peek behind the scenes or make an advanced edit. You do not need to read it or understand it to use Stimma.
        </p>
      </div>

      <template #footer>
        <Button variant="primary" @click="dismissCodeIntro">Got it</Button>
      </template>
    </Modal>

    <!-- Control strip: the compact-tier page header. Name, then status and the run
         controls as its meta, then the workspace actions, then the overflow menu. -->
    <PageHeader tier="compact" class="relative compact:[&_h1]:hidden compact:h-auto compact:min-h-12 compact:gap-1 compact:bg-surface compact:px-page compact:py-0">
      <template #title>
        <template v-if="editingName">
          <input
            ref="nameInputEl"
            v-model="editingNameValue"
            class="min-w-0 max-w-xs rounded-md border border-transparent bg-overlay-subtle px-2 py-1 font-brand text-[18px] leading-6 font-semibold text-content focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40"
            @blur="saveName"
            @keydown.enter.prevent="saveName"
            @keydown.esc.prevent="cancelEditName"
          />
        </template>
        <template v-else>
          <button
            v-if="flow?.name"
            class="max-w-[280px] truncate text-left transition-colors hover:text-content-secondary"
            @click="!isCompact && startEditName()"
            :title="flow.name"
          >
            {{ flow.name }}
          </button>
          <button
            v-else
            class="max-w-[280px] truncate text-left text-content-muted transition-colors hover:text-content-secondary"
            @click="!isCompact && startEditName()"
          >
            Name this flow...
          </button>
        </template>

      </template>

      <template #meta>
        <span v-if="parentName" class="text-[11px] text-content-muted flex-shrink-0">
          Copy of
          <button class="text-accent hover:underline" @click="openParent">{{ parentName }}</button>
        </span>

        <div v-if="copies.length > 0" class="relative flex-shrink-0" ref="copiesRootEl">
          <button
            class="text-[11px] text-content-muted hover:text-content flex items-center gap-1 transition-colors"
            @click="toggleCopies"
            :title="copies.length === 1 ? '1 copy of this flow' : `${copies.length} copies of this flow`"
          >
            <span>{{ copies.length }} {{ copies.length === 1 ? 'copy' : 'copies' }}</span>
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" class="w-icon-inline h-icon-inline opacity-70">
              <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 8.25l-7.5 7.5-7.5-7.5" />
            </svg>
          </button>

          <div
            v-if="copiesOpen"
            class="absolute left-0 mt-1 w-72 bg-surface border border-edge rounded-lg shadow-xl z-menu py-1 max-h-80 overflow-y-auto"
          >
            <button
              v-for="c in copies"
              :key="c.id"
              @click="openCopy(c)"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2"
            >
              <span class="truncate flex-1">{{ c.name || `Flow #${c.id}` }}</span>
              <span
                class="px-1.5 py-0.5 text-[10px] rounded flex-shrink-0"
                :class="copyStateBadge(c.execution_state)"
              >{{ c.execution_state }}</span>
            </button>
          </div>
        </div>
        <!-- Status + execution controls -->
        <FlowStatusPill
          :flow-id="flowId"
          show-pending
          :text-class="flowStatusLabel === 'Done' ? 'text-xs text-content-tertiary' : 'text-xs text-content-secondary'"
          class="flex-shrink-0"
        />
        <!-- Start and Resume are the one accent action while they apply. Pause is
             a quiet ghost that stays visible for as long as the flow runs. -->
        <button
          v-if="showStartButton"
          class="w-9 h-9 compact:w-11 compact:h-11 flex items-center justify-center rounded-md bg-accent/15 text-accent hover:bg-accent/25 transition-colors"
          title="Start"
          aria-label="Start"
          @click="doPlay"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="w-icon-nav h-icon-nav">
            <path fill-rule="evenodd" d="M4.5 5.653c0-1.427 1.529-2.33 2.779-1.643l11.54 6.347c1.295.712 1.295 2.573 0 3.286L7.28 19.99c-1.25.687-2.779-.217-2.779-1.643V5.653Z" clip-rule="evenodd" />
          </svg>
        </button>
        <button
          v-if="showPauseButton"
          class="flex h-8 w-8 items-center justify-center rounded-md text-content-secondary hover:bg-overlay-subtle hover:text-content transition-colors compact:w-11 compact:h-11"
          title="Pause"
          aria-label="Pause"
          @click="doPause"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="w-icon-nav h-icon-nav">
            <path fill-rule="evenodd" d="M6.75 5.25a.75.75 0 0 1 .75-.75H9a.75.75 0 0 1 .75.75v13.5a.75.75 0 0 1-.75.75H7.5a.75.75 0 0 1-.75-.75V5.25Zm7.5 0A.75.75 0 0 1 15 4.5h1.5a.75.75 0 0 1 .75.75v13.5a.75.75 0 0 1-.75.75H15a.75.75 0 0 1-.75-.75V5.25Z" clip-rule="evenodd" />
          </svg>
        </button>
        <button
          v-if="showResumeButton"
          class="w-9 h-9 compact:w-11 compact:h-11 flex items-center justify-center rounded-md bg-accent/15 text-accent hover:bg-accent/25 transition-colors"
          title="Resume"
          aria-label="Resume"
          @click="doPlay"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="w-icon-nav h-icon-nav">
            <path fill-rule="evenodd" d="M4.5 5.653c0-1.427 1.529-2.33 2.779-1.643l11.54 6.347c1.295.712 1.295 2.573 0 3.286L7.28 19.99c-1.25.687-2.779-.217-2.779-1.643V5.653Z" clip-rule="evenodd" />
          </svg>
        </button>
      </template>

      <template #actions>
        <!-- Save Custom Tool. With no backing tool it freezes a new one. Once this
             flow backs a tool, a caret opens a terse menu (Update <tool> / Save as
             New). A dot — on the button and on each drifted row — marks unsaved
             changes vs the saved tool. -->
        <div v-if="!isPhone" class="relative" ref="linkMenuRef">
          <button
            class="relative flex items-center justify-center gap-1.5 px-2 h-8 compact:h-11 compact:min-w-11 rounded-md text-xs font-medium text-content-secondary hover:text-content hover:bg-overlay-subtle transition-colors"
            :title="backingTools.length === 0 ? 'Freeze this flow into a custom tool' : 'Save / update custom tool'"
            aria-label="Save custom tool"
            @click.stop="backingTools.length === 0 ? openFreezeDialog() : toggleLinkMenu()"
          >
            <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-4 h-4">
              <path stroke-linecap="round" stroke-linejoin="round" d="M11.42 15.17 17.25 21A2.652 2.652 0 0 0 21 17.25l-5.877-5.877M11.42 15.17l2.496-3.03c.317-.384.74-.626 1.208-.766M11.42 15.17l-4.655 5.653a2.548 2.548 0 1 1-3.586-3.586l6.837-5.63m5.108-.233c.55-.164 1.163-.188 1.743-.14a4.5 4.5 0 0 0 4.486-6.336l-3.276 3.277a3.004 3.004 0 0 1-2.25-2.25l3.276-3.276a4.5 4.5 0 0 0-6.336 4.486c.091 1.076-.071 2.264-.904 2.95l-.102.085m-1.745 1.437L5.909 7.5H4.5L2.25 3.75l1.5-1.5L7.5 4.5v1.409l4.26 4.26m-1.745 1.437 1.745-1.437" />
            </svg>
            <span class="compact:hidden">Save custom tool</span>
            <span class="hidden compact:inline">Save tool</span>
            <svg v-if="backingTools.length > 0" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" class="w-icon-inline h-icon-inline opacity-70 -mr-0.5">
              <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 8.25l-7.5 7.5-7.5-7.5" />
            </svg>
            <!-- Top-level unsaved-changes dot. -->
            <span
              v-if="anyStale"
              class="absolute top-0.5 right-0.5 w-2 h-2 rounded-full bg-accent ring-2 ring-base"
              title="This flow has unsaved changes vs its custom tool"
            ></span>
          </button>

          <!-- Terse menu (only when this flow already backs a tool) -->
          <div
            v-if="linkMenuOpen && backingTools.length > 0"
            class="absolute right-0 top-full mt-1 z-menu min-w-[220px] bg-surface border border-edge-subtle rounded-lg shadow-xl py-1"
          >
            <button
              v-for="t in backingTools"
              :key="t.id"
              class="w-full px-3 py-2 text-left text-xs flex items-center gap-2 disabled:cursor-default"
              :class="t.has_changes ? 'text-content hover:bg-overlay-light' : 'text-content-muted'"
              :disabled="!t.has_changes || resyncingToolId != null"
              :title="t.has_changes ? 'Re-snapshot this flow into the tool' : 'No changes to save'"
              @click="updateBackingTool(t)"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.8" stroke="currentColor" class="w-4 h-4 flex-shrink-0" :class="[t.has_changes ? 'text-accent' : 'text-content-tertiary', resyncingToolId === t.id ? 'animate-spin' : '']">
                <path stroke-linecap="round" stroke-linejoin="round" d="M16.023 9.348h4.992v-.001M2.985 19.644v-4.992m0 0h4.992m-4.993 0 3.181 3.183a8.25 8.25 0 0 0 13.803-3.7M4.031 9.865a8.25 8.25 0 0 1 13.803-3.7l3.181 3.182m0-4.991v4.99" />
              </svg>
              <span class="truncate flex-1">Update {{ t.name }}</span>
              <!-- Per-row unsaved-changes dot. -->
              <span v-if="t.has_changes" class="w-2 h-2 rounded-full bg-accent flex-shrink-0"></span>
            </button>
            <div class="border-t border-edge-subtle my-1"></div>
            <button
              class="w-full px-3 py-2 text-left text-xs text-content hover:bg-overlay-light flex items-center gap-2"
              @click="openFreezeDialog"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.8" stroke="currentColor" class="w-4 h-4 text-content-tertiary flex-shrink-0">
                <path stroke-linecap="round" stroke-linejoin="round" d="M12 4.5v15m7.5-7.5h-15" />
              </svg>
              Save as New
            </button>
          </div>
        </div>

        <!-- Chat menu: new session, switch session, show/hide panel -->
        <div class="relative" ref="chatMenuContainerRef">
          <!-- Wide screens show the flow and the chat side by side, so the chat
               is a panel toggle. Compact shows one at a time, so it keeps the
               Flow/Chat switch. The sessions chevron is its own bare button. -->
          <div class="flex items-center gap-1">
            <IconButton
              v-if="!isCompact"
              size="lg"
              toggle
              :active="chatPanelOpen"
              :title="chatPanelOpen ? 'Hide chat panel' : 'Show chat panel'"
              aria-label="Chat panel"
              data-testid="flow-chat-toggle"
              @click="chatPanelOpen = !chatPanelOpen"
            >
              <AgentIcon class="h-icon-nav w-icon-nav" />
            </IconButton>
            <SegmentedControl
              v-else
              :model-value="chatPanelOpen ? 'chat' : 'flow'"
              :options="WORKSPACE_MODES"
              aria-label="Workspace"
              class="coarse:[&_button]:min-h-11 coarse:[&_button]:px-3.5"
              @update:model-value="chatPanelOpen = $event === 'chat'"
            />
            <button
              type="button"
              class="w-7 h-7 compact:w-9 compact:h-11 coarse:w-9 coarse:h-11 flex items-center justify-center rounded-md text-content-muted hover:text-content-secondary hover:bg-overlay-subtle transition-colors"
              :class="showChatMenu ? 'bg-overlay-subtle text-content-secondary' : ''"
              title="Chat sessions"
              aria-label="Chat sessions"
              aria-haspopup="menu"
              :aria-expanded="showChatMenu"
              @click="toggleChatMenu"
            >
              <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" class="w-icon-inline h-icon-inline opacity-70">
                <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 8.25l-7.5 7.5-7.5-7.5" />
              </svg>
            </button>
          </div>

          <div
            v-if="showChatMenu"
            class="absolute right-0 mt-1 w-72 bg-surface border border-edge rounded-lg shadow-xl z-menu py-1"
          >
            <button
              @click="handleNewChatSession"
              :disabled="creatingChatSession"
              class="w-full px-3 py-1.5 text-left text-xs text-accent hover:bg-accent/10 transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="M12 4.5v15m7.5-7.5h-15" />
              </svg>
              {{ creatingChatSession ? 'Starting new session…' : 'New chat session' }}
            </button>

            <div class="border-t border-edge my-1"></div>

            <div class="px-3 pt-1 pb-1 text-xs font-semibold text-content-secondary">
              Switch to session
            </div>
            <div v-if="loadingChatSessions" class="px-3 py-2 text-xs text-content-muted italic">
              Loading…
            </div>
            <div v-else-if="chatSessionsError" class="px-3 py-2 text-xs text-red-400">
              Couldn't load sessions.
            </div>
            <div v-else-if="flowChatSessions.length === 0" class="px-3 py-2 text-xs text-content-muted italic">
              No past sessions.
            </div>
            <div v-else class="max-h-64 overflow-y-auto">
              <button
                v-for="session in flowChatSessions"
                :key="session.id"
                @click="handleSwitchChatSession(session.id)"
                class="w-full px-3 py-1.5 text-left text-xs transition-colors flex items-center gap-2"
                :class="session.id === flowChatId
                  ? 'bg-accent/10 text-accent'
                  : 'text-content-secondary hover:bg-surface-raised'"
              >
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5 flex-shrink-0 opacity-70">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M8.625 12a.375.375 0 1 1-.75 0 .375.375 0 0 1 .75 0Zm0 0H8.25m4.125 0a.375.375 0 1 1-.75 0 .375.375 0 0 1 .75 0Zm0 0H12m4.125 0a.375.375 0 1 1-.75 0 .375.375 0 0 1 .75 0Zm0 0h-.375M21 12c0 4.556-4.03 8.25-9 8.25a9.764 9.764 0 0 1-2.555-.337A5.972 5.972 0 0 1 5.41 20.97a5.969 5.969 0 0 1-.474-.065 4.48 4.48 0 0 0 .978-2.025c.09-.457-.133-.901-.467-1.226C3.93 16.178 3 14.189 3 12c0-4.556 4.03-8.25 9-8.25s9 3.694 9 8.25Z" />
                </svg>
                <span class="truncate flex-1">{{ sessionDisplayName(session) }}</span>
                <span class="text-[10px] text-content-muted flex-shrink-0 ml-1">{{ formatSessionTime(session.updated_at) }}</span>
              </button>
            </div>

            <div class="border-t border-edge my-1"></div>

            <button
              @click="handleToggleChatPanel"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2"
            >
              <svg v-if="chatPanelOpen" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="M13.5 4.5 21 12m0 0-7.5 7.5M21 12H3" />
              </svg>
              <svg v-else xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="M10.5 19.5 3 12m0 0 7.5-7.5M3 12h18" />
              </svg>
              {{ chatPanelOpen ? 'Hide chat panel' : 'Show chat panel' }}
            </button>
          </div>
        </div>

      </template>

      <template #menu>
        <!-- Overflow menu -->
        <div class="relative compact:hidden" ref="menuContainerRef">
          <OverflowButton size="lg" @click="toggleMenu" />

          <!-- Dropdown menu -->
          <div
            v-if="showMenu"
            class="absolute right-0 mt-1 w-48 bg-surface border border-edge rounded-lg shadow-xl z-menu py-1"
          >
            <button
              @click="doCopy"
              :disabled="copying"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="M15.666 3.888A2.25 2.25 0 0 0 13.5 2.25h-3c-1.03 0-1.9.693-2.166 1.638m7.332 0c.055.194.084.4.084.612v0a.75.75 0 0 1-.75.75H9a.75.75 0 0 1-.75-.75v0c0-.212.03-.418.084-.612m7.332 0c.646.049 1.288.11 1.927.184 1.1.128 1.907 1.077 1.907 2.185V19.5a2.25 2.25 0 0 1-2.25 2.25H6.75A2.25 2.25 0 0 1 4.5 19.5V6.257c0-1.108.806-2.057 1.907-2.185a48.208 48.208 0 0 1 1.927-.184" />
              </svg>
              {{ copying ? 'Making a copy…' : 'Make a copy' }}
            </button>
            <div class="border-t border-edge my-1"></div>
            <button
              @click="handleRename"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="m16.862 4.487 1.687-1.688a1.875 1.875 0 1 1 2.652 2.652L6.832 19.82a4.5 4.5 0 0 1-1.897 1.13l-2.685.8.8-2.685a4.5 4.5 0 0 1 1.13-1.897L16.863 4.487Zm0 0L19.5 7.125" />
              </svg>
              Rename flow
            </button>
            <div class="border-t border-edge my-1"></div>
            <button
              v-if="hasInputFields"
              @click="resetInputsToDefaults"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="M16.023 9.348h4.992V4.356m-1.636 14.288A9 9 0 1 1 21 12.75v-3" />
              </svg>
              Reset inputs
            </button>
            <button
              v-if="isDev"
              @click="handleShowCodeIntroModal"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2"
            >
              <BoltIcon class="w-3.5 h-3.5 text-accent" />
              Show code intro
            </button>
            <button
              @click="handleReparseFlow"
              :disabled="reparsingFlow"
              class="w-full px-3 py-1.5 text-left text-xs text-content-secondary hover:bg-surface-raised transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="M16.023 9.348h4.992V4.356m-1.636 14.288A9 9 0 1 1 21 12.75v-3" />
              </svg>
              {{ reparsingFlow ? 'Re-processing…' : 'Re-process flow' }}
            </button>
            <div class="border-t border-edge my-1"></div>
            <button
              @click="handleClearFlow"
              :disabled="clearingFlow"
              class="w-full px-3 py-1.5 text-left text-xs text-red-500 hover:bg-red-500/10 transition-colors flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
              </svg>
              {{ clearingFlow ? 'Clearing…' : 'Clear flow' }}
            </button>
            <button
              @click="handleDelete"
              class="w-full px-3 py-1.5 text-left text-xs text-red-500 hover:bg-red-500/10 transition-colors flex items-center gap-2"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
              </svg>
              Delete flow
            </button>
          </div>
        </div>
      </template>
    </PageHeader>

    <!-- Main row: (main column + resize handle) wrapper + chat sidebar -->
    <div class="flex flex-1 min-h-0 relative">
      <!-- Left wrapper: tab subheader spans main column AND resize handle so its border butts against the chat panel's left divider -->
      <div class="flex-1 flex flex-col min-w-0">
        <!-- View tabs strip: Steps / Workflow / Code sit on top of the pane they
             switch, on every layout. -->
        <div class="flex items-center px-page border-b border-edge-subtle flex-shrink-0">
          <SegmentedControl
            class="my-2"
            :model-value="viewMode"
            :options="VIEW_MODES"
            aria-label="Flow view"
            @update:model-value="setViewMode($event)"
          />

          <div class="ml-auto flex items-center gap-2 py-1">
            <div v-if="viewMode === 'graph' && !programAttentionError" class="flex items-center gap-1">
              <SegmentedControl
                :model-value="graphCollapseForeach ? 'collapsed' : 'expanded'"
                :options="GRAPH_DETAIL_MODES"
                aria-label="Graph detail"
                title="Collapse foreach iterations into a single super-node, or show every iteration's equations as raw graph nodes"
                @update:model-value="graphCollapseForeach = $event === 'collapsed'"
              />
            </div>
          </div>
        </div>

        <FlowAttentionBanner
          v-if="showFlowAttentionBanner"
          class="mx-4 mt-4 flex-shrink-0"
          :error="attentionError"
          :error-source="attentionErrorSource"
          :blocked="allBlocked && !programAttentionError"
          :agent-busy="agentBusy"
          :fixing="fixingWithAgent"
          :dev-mode="isDev"
          :can-pause="flow?.execution_state === 'running'"
          @fix="handleAttentionFix"
          @unblock="askAgentForHelpUnblocking"
          @pause="doPause"
        />

        <!-- Inner row: main column | resize handle -->
        <div class="flex flex-1 min-h-0">
          <!-- Main column -->
          <div class="flex-1 flex flex-col min-w-0">

            <!-- Steps mode: single scroll region with Inputs, Steps, Outputs cards -->
            <div v-if="viewMode === 'compact'" class="flex-1 overflow-y-auto px-page py-section custom-scrollbar">
              <div class="mx-auto max-w-[960px] space-y-section">
                <div class="relative">
                  <!-- Inputs, steps and outputs are flat sections on the page,
                       separated by the section gap. -->
                  <div
                    class="space-y-section"
                    :class="programAttentionError ? 'opacity-40 grayscale pointer-events-none' : ''"
                  >
                <!-- Inputs: flat like the phases and outputs (one surface
                     treatment down the column). The heading row carries the
                     section's one action: Edit inputs, Revert / Apply while
                     dirty, or Hide inputs once a finished flow is open. -->
                <section v-if="hasInputFields" class="relative" data-testid="flow-inputs-card">
                  <div class="mb-2 flex items-center justify-between gap-3">
                    <h2 class="text-sm font-semibold text-content-secondary">Inputs</h2>
                    <div v-if="inputsDirty" class="-my-1 -mr-2 flex items-center gap-1.5">
                      <button
                        type="button"
                        class="text-[11px] px-2 py-1 rounded-md text-content-secondary hover:text-content hover:bg-overlay-subtle disabled:opacity-40 disabled:cursor-not-allowed compact:min-h-11"
                        :disabled="submittingInputs"
                        @click="inputFormRef?.discardChanges()"
                        title="Discard unsaved input changes"
                      >Revert</button>
                      <button
                        type="button"
                        class="text-[11px] px-2 py-1 rounded-md bg-accent text-accent-on hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed font-medium compact:min-h-11"
                        :disabled="!inputsValid || submittingInputs"
                        @click="inputFormRef?.applyChanges()"
                        title="Apply the changed inputs to this flow"
                      >{{ submittingInputs ? 'Applying…' : 'Apply inputs' }}</button>
                    </div>
                    <button
                      v-else-if="inputsCollapsed"
                      type="button"
                      class="-my-1 -mr-2 flex-shrink-0 rounded-md px-2 py-1 text-sm font-medium text-content-secondary hover:bg-overlay-subtle hover:text-content transition-colors compact:min-h-11"
                      aria-label="Edit inputs"
                      :aria-expanded="false"
                      @click="inputsOpen = true"
                    >Edit inputs</button>
                    <button
                      v-else-if="inputsFinished && !inputsNeeded"
                      type="button"
                      class="-my-1 -mr-2 flex-shrink-0 rounded-md px-2 py-1 text-xs font-medium text-content-secondary hover:bg-overlay-subtle hover:text-content transition-colors compact:min-h-11"
                      aria-label="Hide inputs"
                      :aria-expanded="true"
                      @click="inputsOpen = false"
                    >Hide inputs</button>
                  </div>
                  <!-- A finished flow leads with a one-glance summary so execution and
                       outputs own the first screen; the full form stays mounted below. -->
                  <dl v-if="inputsCollapsed" class="min-w-0 space-y-1.5" data-testid="flow-inputs-summary">
                    <div v-for="row in inputsSummaryRows" :key="row.key" class="flex items-baseline gap-3 leading-5">
                      <dt class="w-28 flex-shrink-0 truncate text-sm leading-5 text-content-tertiary compact:w-24">{{ row.label }}</dt>
                      <dd
                        class="min-w-0 flex-1 truncate leading-5 text-content"
                        :class="row.mono ? 'font-mono text-[13px] tabular-nums' : 'text-sm'"
                      >{{ row.value }}</dd>
                    </div>
                    <div v-if="inputsSummaryMore > 0" class="text-xs text-content-muted">+{{ inputsSummaryMore }} more</div>
                  </dl>
                  <div v-show="!inputsCollapsed">
                    <FlowInputForm
                      ref="inputFormRef"
                      :project-id="flow ? (flow.project_id ?? null) : undefined"
                      :schema="flow?.input_schema || null"
                      :initial-values="flow?.inputs || null"
                      :applying="submittingInputs"
                      @submit="onInputSubmit"
                      @update:dirty="inputsDirty = $event"
                      @update:valid="inputsValid = $event"
                    />
                  </div>
                </section>

                <div
                  v-if="showFlowEmptyState"
                  class="min-h-[360px] flex items-center justify-center px-6 py-12"
                >
                  <div class="max-w-md text-center">
                    <div class="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-full border border-accent/30 bg-accent/10 text-accent">
                      <svg xmlns="http://www.w3.org/2000/svg" class="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke-width="1.7" stroke="currentColor">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M13 3 4 14h7l-1 7 9-11h-7l1-7Z" />
                      </svg>
                    </div>
                    <div class="text-[15px] font-semibold text-content">No flow yet</div>
                    <div class="mt-2 text-[13px] leading-relaxed text-content-muted">
                      Describe the workflow in chat. The assistant will turn it into inputs, steps, and outputs here.
                    </div>
                    <button
                      v-if="!chatPanelOpen"
                      type="button"
                      class="mt-4 rounded-md bg-accent px-3 py-1.5 text-[12px] font-medium text-accent-on hover:bg-accent/90"
                      @click="chatPanelOpen = true"
                    >
                      Open chat
                    </button>
                  </div>
                </div>

                <template v-else>
                    <!-- Steps card (headingless) -->
                    <section>
                      <div>
                        <ConnectionError v-if="state.loadError.value" @retry="state.loadAll" />
                        <div v-else-if="state.loading.value && !state.phaseTree.value" class="text-content-muted text-sm py-8 text-center">
                          Loading flow…
                        </div>
                        <template v-else>
                          <PhaseTree
                            :root="state.phaseTree.value?.root || null"
                            :equations-by-key="state.equationsByKey.value"
                            :tasks="state.tasks.value"
                            :load-error="programAttentionError"
                            :focused-task-id="focusedTaskId"
                            :execution-state="flow?.execution_state || 'idle'"
                            :dev-mode="isDev"
                            @invalidate-phase="doInvalidatePhase"
                            @invalidate-equation="doInvalidateEquation"
                            @reselect-equation="doReselectEquation"
                            @resolve-task="onResolveTask"
                            @resolve-error-task="onResolveErrorTask"
                            @focus-task="(t) => focusedTaskId = t.task_id"
                            @edit-flow="openChatForEdit"
                            @fix-step-with-agent="askAgentToFixStep"
                            @register-task-ref="registerTaskRef"
                          />
                        </template>
                      </div>
                    </section>

                    <!-- Outputs section (DeliveryPanel self-hides when no items) -->
                    <DeliveryPanel
                      :equations-by-key="state.equationsByKey.value"
                      @invalidate-equation="doInvalidateEquation"
                      @fix-step-with-agent="askAgentToFixStep"
                    />
                </template>
                  </div>
                  <div
                    v-if="programAttentionError"
                    class="absolute inset-0 rounded-lg bg-base/35"
                    aria-hidden="true"
                  />
                </div>
              </div>
            </div>

            <!-- Graph view (full area, inputs/outputs live inside the graph) -->
            <div v-else-if="viewMode === 'graph'" class="flex-1 min-h-0 relative flex flex-col">
              <div class="relative flex-1 min-h-0">
                <div
                  v-if="showFlowEmptyState && !programAttentionError"
                  class="flex h-full items-center justify-center px-6 py-12"
                >
                  <div class="max-w-md text-center">
                    <div class="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-full border border-accent/30 bg-accent/10 text-accent">
                      <svg xmlns="http://www.w3.org/2000/svg" class="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke-width="1.7" stroke="currentColor">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M13 3 4 14h7l-1 7 9-11h-7l1-7Z" />
                      </svg>
                    </div>
                    <div class="text-[15px] font-semibold text-content">No flow yet</div>
                    <div class="mt-2 text-[13px] leading-relaxed text-content-muted">
                      Describe the workflow in chat. The assistant will turn it into inputs, steps, and outputs here.
                    </div>
                    <button
                      v-if="!chatPanelOpen"
                      type="button"
                      class="mt-4 rounded-md bg-accent px-3 py-1.5 text-[12px] font-medium text-accent-on hover:bg-accent/90"
                      @click="chatPanelOpen = true"
                    >
                      Open chat
                    </button>
                  </div>
                </div>
                <EquationGraph
                  v-else
                  :class="programAttentionError ? 'opacity-40 grayscale pointer-events-none' : ''"
                  :equations-by-key="state.equationsByKey.value"
                  :tasks="state.tasks.value"
                  :execution-state="flow?.execution_state || 'idle'"
                  :dev-mode="isDev"
                  :collapse-foreach="graphCollapseForeach"
                  :flow-id="flowId"
                  :input-schema="flow?.input_schema || null"
                  :input-values="flow?.inputs || null"
                  :submitting-inputs="submittingInputs"
                  @invalidate-equation="doInvalidateEquation"
                  @fix-step-with-agent="askAgentToFixStep"
                  @resolve-task="onResolveTask"
                  @resolve-error-task="onResolveErrorTask"
                  @edit-flow="openChatForEdit"
                  @update-inputs="onPanelInputUpdate"
                />
                <div
                  v-if="programAttentionError"
                  class="absolute inset-0 bg-base/35"
                  aria-hidden="true"
                />
              </div>
            </div>

            <!-- Code view (full area) -->
            <div v-else-if="viewMode === 'code'" class="flex-1 min-h-0 relative flex flex-col">
              <div
                v-if="codeDirty || savingCode"
                class="flex items-center gap-2 px-4 py-1.5 border-y border-edge-subtle bg-accent/5 min-h-[40px]"
                :class="showFlowAttentionBanner ? '' : 'border-t-0'"
              >
                <span class="text-[12px] text-content-secondary">
                  Unsaved changes in <code class="font-mono text-[11px] text-content">program.py</code>
                </span>
                <span v-if="savingCode" class="text-[11px] text-content-muted">Re-processing flow…</span>
                <div class="ml-auto flex items-center gap-1.5">
                  <button
                    type="button"
                    class="text-[11px] px-2 py-1 rounded border border-edge-subtle text-content-secondary hover:bg-overlay-subtle disabled:opacity-40"
                    :disabled="savingCode"
                    @click="revertCodeEdit"
                    title="Discard unsaved code changes"
                  >Revert</button>
                  <button
                    type="button"
                    class="text-[11px] px-2 py-1 rounded bg-accent text-accent-on hover:bg-accent/90 disabled:opacity-50"
                    :disabled="!codeDirty || savingCode"
                    @click="saveCodeEdit"
                    title="Save program.py and re-process the flow"
                  >{{ savingCode ? 'Saving…' : 'Save' }}</button>
                </div>
              </div>
              <FlowCodeView
                ref="codeViewRef"
                :code="programCodeDraft"
                :baseline-code="programCode"
                :loading="programCodeLoading"
                :editing="true"
                :error-lines="codeErrorLines"
                @update:code="handleCodeDraftUpdate"
                @update:dirty="codeDirty = $event"
                @save-request="saveCodeEdit"
                class="flex-1 min-h-0"
              >
                <template #below-editor>
                  <FlowCodeErrorsPanel
                    :errors="codeErrors"
                    :selected-id="selectedCodeErrorId"
                    @select="onSelectCodeError"
                  />
                </template>
              </FlowCodeView>
            </div>
          </div>

          <!-- Resize handle (inside left wrapper so the tab subheader's border extends across it) -->
          <div
            v-if="chatPanelOpen"
            class="w-1 flex-shrink-0 cursor-col-resize select-none hover:bg-accent/40 active:bg-accent/60 transition-colors compact:hidden"
            @mousedown="startChatResize"
          />
        </div>
      </div>

      <!-- Chat sidebar (open by default) -->
      <div v-if="chatPanelOpen" class="flex-shrink-0 border-l border-edge-subtle flex flex-col bg-surface compact:absolute compact:inset-0 compact:z-chrome compact:!w-full compact:border-l-0" :style="isCompact ? {} : { width: chatPanelWidth + 'px', minWidth: CHAT_MIN_WIDTH + 'px', maxWidth: `max(${CHAT_MIN_WIDTH}px, calc(100% - ${STEPS_MIN_WIDTH}px))` }">

        <div class="flex-1 min-h-0 flex flex-col">
          <div v-if="chatLoading" class="flex-1 flex items-center justify-center text-[12px] text-content-muted">
            Connecting…
          </div>
          <div v-else-if="chatError" class="flex-1 flex items-center justify-center px-4 text-center">
            <div class="space-y-2">
              <div class="text-[13px] text-red-400">Couldn't open chat.</div>
              <button
                class="text-[12px] px-2 py-1 rounded bg-overlay-subtle border border-edge text-content hover:bg-overlay-hover"
                @click="ensureFlowChat"
              >Retry</button>
            </div>
          </div>
          <ChatView
            v-else-if="flowChatId != null"
            :key="flowChatId"
            :chat-id="flowChatId"
            :embedded="true"
            class="flex-1 min-h-0"
          >
            <template #context-header>
              <FlowContextTray />
            </template>
          </ChatView>
        </div>
      </div>
    </div>

    <!-- Save as Tool (freeze) dialog — create when freezeEditTool is null,
         edit-settings when it holds a backing tool row. -->
    <FreezeToolDialog
      :show="showFreezeDialog"
      :flow-id="flowId"
      :flow-name="flow?.name"
      :flow-output-names="flowOutputNames"
      :available-input-names="flowInputNames"
      :hitl-equations="flowHitlEquations"
      :tool="freezeEditTool"
      @cancel="showFreezeDialog = false; freezeEditTool = null"
      @saved="handleFreezeSaved"
      @deleted="handleFreezeDeleted"
      @open-flow="showFreezeDialog = false; freezeEditTool = null"
    />
  </div>
</template>

<script setup lang="ts">
import { formatDate, formatRelativeShort } from '../utils/timeFormat'
import { hasEscapeLayer } from '../utils/escapeLayers.js'
import { mobileRecoveryEnabled } from '../composables/useMobileRecovery.js'
import { ref, computed, watch, nextTick, onMounted, onUnmounted, onActivated, onDeactivated, provide, type WatchStopHandle } from 'vue'
import { setCompactTitle, setCompactMenu } from '../composables/useCompactChrome'
import RenameSheet from '../components/compact/RenameSheet.vue'
import Sheet from '../components/ui/Sheet.vue'
import ProjectPickerSubmenu from '../components/ProjectPickerSubmenu.vue'
import { useEntityMove } from '../composables/useEntityMove'
import { useViewport } from '../composables/useViewport'
import { useRoute, useRouter } from 'vue-router'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import ConnectionError from '../components/ConnectionError.vue'
import AgentIcon from '../components/icons/AgentIcon.vue'
import PhaseTree from '../components/flow/PhaseTree.vue'
import DeliveryPanel from '../components/flow/DeliveryPanel.vue'
import EquationGraph from '../components/flow/EquationGraph.vue'
import FlowAttentionBanner from '../components/flow/FlowAttentionBanner.vue'
import FlowCodeView from '../components/flow/FlowCodeView.vue'
import FlowCodeErrorsPanel from '../components/flow/FlowCodeErrorsPanel.vue'
import FlowInputForm from '../components/flow/FlowInputForm.vue'
import FlowStatusPill from '../components/flow/FlowStatusPill.vue'
import FreezeToolDialog from '../components/flow/FreezeToolDialog.vue'
import { useProvidersApi } from '../composables/useProvidersApi'
import ChatView from './ChatView.vue'
import FlowContextTray from '../components/flow/FlowContextTray.vue'
import { FLOW_CHAT_ID_KEY } from '../composables/useFlowReferences'
import SlideshowMode from '../components/SlideshowMode.vue'
import SlideshowBarButton from '../components/SlideshowBarButton.vue'
import { flowActionForKey } from '../utils/slideshowHostKeys'
import { useFlowState } from '../composables/useFlowState'
import { useFlowCodeErrors } from '../composables/useFlowCodeErrors'
import { useFlowsApi, type Flow, type FlowTask, type FlowEquation, type PhaseNode as PhaseNodeType } from '../composables/useFlowsApi'
import { useWebSocket } from '../composables/useWebSocket'
import { useSlideshow } from '../composables/useSlideshow'
import { useMediaApi } from '../composables/useMediaApi'
import { useToasts, reportActionError } from '../composables/useToasts'
import { devModeRef } from '../appConfig'
import { flowMediaSlideshowKey } from '../components/flow/flowMediaSlideshow'
import { makeStorageKey } from '../utils/storageKeys'
import { parseFlowError } from '../utils/flowErrors'
import { bgClass, textClass } from '../utils/statusColors'
import { BoltIcon, CheckCircleIcon } from '@heroicons/vue/24/solid'
import { ArrowPathIcon, CheckIcon, ExclamationCircleIcon } from '@heroicons/vue/24/outline'
import { BoltIcon as FlowGlyph } from '@heroicons/vue/24/outline'
import Modal from '../components/ui/Modal.vue'
import Button from '../components/ui/Button.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import IconButton from '../components/ui/IconButton.vue'
import PageHeader from '../components/ui/PageHeader.vue'
import OverflowButton from '../components/ui/OverflowButton.vue'
import { useFlowStatus } from '../composables/useFlowStatus'
import { syncedStorage } from '../utils/workspaceStore'

const props = defineProps<{ id?: string | number }>()
const route = useRoute()
const { isCompact, isRoomy } = useViewport()
// Phone: Save custom tool lives in the header menu, not beside the workspace switch.
const isPhone = computed(() => isCompact.value && !isRoomy.value)
const router = useRouter()
const { fetchProvidersAndTools } = useProvidersApi()
const api = useFlowsApi()
const { getMediaItem } = useMediaApi()
const { addToast } = useToasts()
const { slideshowState, enterSlideshow, exitSlideshow: exitBaseSlideshow, updateCurrentMediaId } = useSlideshow()

const flowId = computed(() => {
  const p = props.id ?? route.params.id
  if (p == null) return null
  return String(p)
})

const state = useFlowState(flowId)
const flow = state.flow
const { label: flowStatusLabel } = useFlowStatus(flowId)

// Mode switches use the kit's segmented control (DESIGN.md 2: Tabs/SegmentedControl).
const VIEW_MODES = [
  { label: 'Steps', value: 'compact' },
  { label: 'Workflow', value: 'graph' },
  { label: 'Code', value: 'code' },
]
const WORKSPACE_MODES = [
  { label: 'Flow', value: 'flow', icon: FlowGlyph },
  { label: 'Chat', value: 'chat', icon: AgentIcon },
]
const GRAPH_DETAIL_MODES = [
  { label: 'Collapsed', value: 'collapsed' },
  { label: 'Expanded', value: 'expanded' },
]

// ----- Save as Tool (freeze) -----
const showFreezeDialog = ref(false)
// null → create mode; a UserTool row → edit mode (same dialog).
const freezeEditTool = ref<any | null>(null)

// Custom tools frozen from this flow. The "Save as Custom Tool" control stays
// the primary; once this flow backs a tool a caret menu offers "Update <tool>"
// (resync) + "Save as New", and a dot marks the flow as drifted from a tool.
// Each item carries has_changes (server-computed snapshot drift).
const backingTools = ref<any[]>([])
const linkMenuOpen = ref(false)
const resyncingToolId = ref<number | string | null>(null)
const linkMenuRef = ref<HTMLElement | null>(null)

// Any backing tool whose snapshot is stale vs the current flow → show the dot.
const anyStale = computed(() => backingTools.value.some((t) => t?.has_changes))

async function loadBackingTools() {
  const id = flowId.value
  if (id == null) {
    backingTools.value = []
    return
  }
  try {
    const base = getApiBase()
    const resp = await axios.get(`${base}/flows/${id}/tools`)
    backingTools.value = Array.isArray(resp.data) ? resp.data : []
  } catch (e) {
    // Non-fatal: the link affordance just won't show.
    backingTools.value = []
  }
}

watch(flowId, () => loadBackingTools(), { immediate: true })
// Recompute drift whenever the flow's program changes, so the dot is live.
watch(() => flow.value?.program_hash, () => loadBackingTools())

// Flow's declared output names. Prefer the STP output_schema property keys;
// fall back to equations flagged is_output (their output_name).
const flowOutputNames = computed<string[]>(() => {
  const names = new Set<string>()
  const schema = flow.value?.output_schema
  if (schema && typeof schema === 'object') {
    // STP output_schema is { properties: { <name>: {...} } } or a flat map.
    const props = (schema as any).properties
    const src = props && typeof props === 'object' ? props : schema
    for (const key of Object.keys(src)) {
      // Skip schema meta keys when we fell through to the flat-map case.
      if (['type', 'properties', 'required'].includes(key)) continue
      names.add(key)
    }
  }
  for (const eq of state.equationsByKey.value.values()) {
    if (eq.is_output && eq.output_name) names.add(eq.output_name)
  }
  return Array.from(names)
})

// Flow's declared input names (STP parameter_schema property keys), so the
// freeze dialog can validate a chosen task type's required inputs are exposed.
const flowInputNames = computed<string[]>(() => {
  const schema = flow.value?.input_schema
  if (!schema || typeof schema !== 'object') return []
  const props = (schema as any).properties
  const src = props && typeof props === 'object' ? props : schema
  return Object.keys(src).filter((k) => !['type', 'properties', 'required'].includes(k))
})

// Raw HITL equations for the dialog to derive resolve-pause rows.
const flowHitlEquations = computed(() =>
  Array.from(state.equationsByKey.value.values())
    .filter((eq) => eq.equation_type === 'hitl' || !!eq.hitl_kind)
    .map((eq) => ({
      equation_key: eq.equation_key,
      equation_type: eq.equation_type,
      hitl_kind: eq.hitl_kind,
      hitl_count: eq.hitl_count ?? eq.slot_count ?? null,
      display_name: eq.display_name,
      description: eq.description,
    })),
)

// Open the dialog in CREATE mode (freeze a brand-new tool from this flow).
// (Editing an existing tool's settings lives on the tool's own page.)
function openFreezeDialog() {
  linkMenuOpen.value = false
  freezeEditTool.value = null
  showFreezeDialog.value = true
}

// Toggle the link menu; refetch drift on open so "Update" / the dot reflect the
// flow's *current* program (the program_hash watch can miss out-of-band saves).
function toggleLinkMenu() {
  const opening = !linkMenuOpen.value
  linkMenuOpen.value = opening
  if (opening) loadBackingTools()
}

// One-click "update tool from this flow": re-snapshot the flow's program +
// inputs into the existing tool, keeping its id/pins/settings.
async function updateBackingTool(tool: any) {
  linkMenuOpen.value = false
  if (resyncingToolId.value != null) return
  resyncingToolId.value = tool.id
  try {
    const base = getApiBase()
    const resp = await axios.post(`${base}/user-tools/${tool.id}/resync`)
    try { await fetchProvidersAndTools(true) } catch (_) { /* best-effort */ }
    await loadBackingTools()
    addToast(`Updated "${resp.data?.name || tool.name}" from this flow`, 'success', 3500)
  } catch (err: any) {
    const detail = err?.response?.data?.detail || err?.message || 'Failed to update tool'
    addToast(typeof detail === 'string' ? detail : 'Failed to update tool', 'error', 6000)
  } finally {
    resyncingToolId.value = null
  }
}

async function handleFreezeSaved(tool: any) {
  const wasEdit = !!freezeEditTool.value
  showFreezeDialog.value = false
  freezeEditTool.value = null
  if (tool?.id == null) {
    addToast('Tool saved.', 'success', 3000)
    return
  }
  // Keep the link affordance in sync with what was just saved.
  await loadBackingTools()
  // Refresh the tool namespace so the freshly-registered tool is available.
  let tools: any[] = []
  try {
    ({ tools } = await fetchProvidersAndTools(true))
  } catch (e) {
    /* refresh is best-effort; the backend already registered the tool */
  }
  // On EDIT, stay put — the user is mid-flow. On CREATE, open the new tool so
  // they immediately see what they made (its full id is a slug we resolve from
  // the refreshed cache by matching the user_tool_id we just saved).
  if (wasEdit) {
    addToast(`Tool "${tool.name}" updated`, 'success', 3000)
    return
  }
  addToast(`Tool "${tool.name}" created`, 'success', 3000)
  const match = (tools || []).find((t: any) => t?.metadata?.user_tool_id === tool.id)
  if (match?.full_tool_id) {
    router.push({ name: 'tool', params: { fullToolId: match.full_tool_id } })
  }
}

function handleFreezeDeleted() {
  showFreezeDialog.value = false
  freezeEditTool.value = null
  loadBackingTools()
  fetchProvidersAndTools(true).catch(() => {})
}

// Close the link menu on outside click.
function onLinkMenuOutside(e: MouseEvent) {
  if (linkMenuOpen.value && linkMenuRef.value && !linkMenuRef.value.contains(e.target as Node)) {
    linkMenuOpen.value = false
  }
}
onMounted(() => document.addEventListener('click', onLinkMenuOutside))
onUnmounted(() => document.removeEventListener('click', onLinkMenuOutside))

function isVisibleFlowEquation(eq: FlowEquation): boolean {
  if (eq.is_scaffolding && eq.status !== 'failed') return false
  if (eq.equation_type === 'code' && eq.status !== 'failed') return false
  return true
}

function getOrderedPhaseEquations(phasePath: string[]): FlowEquation[] {
  const pathKey = JSON.stringify(phasePath || [])
  const allInPhase = Array.from(state.equationsByKey.value.values()).filter((eq) =>
    JSON.stringify(eq.phase_path || []) === pathKey
  )
  const keys = new Set(allInPhase.map((eq) => eq.equation_key))
  const indexOf = new Map<string, number>()
  allInPhase.forEach((eq, index) => indexOf.set(eq.equation_key, index))

  const inDegree = new Map<string, number>()
  const outEdges = new Map<string, string[]>()
  for (const eq of allInPhase) {
    inDegree.set(eq.equation_key, 0)
    outEdges.set(eq.equation_key, [])
  }
  for (const eq of allInPhase) {
    for (const dep of eq.dependencies || []) {
      if (!keys.has(dep)) continue
      outEdges.get(dep)?.push(eq.equation_key)
      inDegree.set(eq.equation_key, (inDegree.get(eq.equation_key) || 0) + 1)
    }
  }

  const ready: string[] = []
  for (const eq of allInPhase) {
    if ((inDegree.get(eq.equation_key) || 0) === 0) ready.push(eq.equation_key)
  }
  ready.sort((a, b) => (indexOf.get(a) || 0) - (indexOf.get(b) || 0))

  const byKey = new Map(allInPhase.map((eq) => [eq.equation_key, eq]))
  const ordered: FlowEquation[] = []
  while (ready.length > 0) {
    const key = ready.shift()!
    const eq = byKey.get(key)
    if (eq) ordered.push(eq)
    for (const next of outEdges.get(key) || []) {
      const degree = (inDegree.get(next) || 0) - 1
      inDegree.set(next, degree)
      if (degree === 0) {
        const nextIndex = indexOf.get(next) || 0
        let insertAt = 0
        while (insertAt < ready.length && (indexOf.get(ready[insertAt]) || 0) < nextIndex) insertAt++
        ready.splice(insertAt, 0, next)
      }
    }
  }

  if (ordered.length < allInPhase.length) {
    for (const eq of allInPhase) {
      if (!ordered.includes(eq)) ordered.push(eq)
    }
  }

  return ordered.filter(isVisibleFlowEquation)
}

function extractTaskMediaIds(task: FlowTask): number[] {
  const payload: any = task.payload || {}

  if (task.task_type === 'select') {
    const raw = Array.isArray(payload.candidates)
      ? payload.candidates
      : (Array.isArray(payload.options) ? payload.options : [])

    return raw
      .map((candidate: any) => {
        if (typeof candidate === 'number') return candidate
        if (candidate && typeof candidate === 'object') {
          const mediaId = candidate.media_id ?? candidate.mediaId ?? candidate.id ?? null
          return typeof mediaId === 'number' ? mediaId : null
        }
        return null
      })
      .filter((mediaId: number | null): mediaId is number => typeof mediaId === 'number' && Number.isFinite(mediaId))
  }

  if (task.task_type === 'approve') {
    const mediaId = payload.media_id ?? payload.mediaId ?? payload.asset?.media_id ?? payload.asset ?? null
    return typeof mediaId === 'number' && Number.isFinite(mediaId) ? [mediaId] : []
  }

  return []
}

function collectFlowMediaIds(): number[] {
  const root = state.phaseTree.value?.root
  if (!root) return []

  const tasksByEquationKey = new Map<string, FlowTask[]>()
  for (const task of state.tasks.value) {
    const tasks = tasksByEquationKey.get(task.equation_key) || []
    tasks.push(task)
    tasksByEquationKey.set(task.equation_key, tasks)
  }

  const orderedIds: number[] = []
  const seen = new Set<number>()
  const pushMediaIds = (mediaIds: number[] | null | undefined) => {
    for (const mediaId of mediaIds || []) {
      if (!Number.isFinite(mediaId) || seen.has(mediaId)) continue
      seen.add(mediaId)
      orderedIds.push(mediaId)
    }
  }

  const walkPhaseNode = (node: PhaseNodeType) => {
    const shouldIncludeDirectContent = node.path.length > 0 || node.children.length === 0
    if (shouldIncludeDirectContent) {
      for (const eq of getOrderedPhaseEquations(node.path || [])) {
        pushMediaIds(eq.result_media_ids)
        const tasks = tasksByEquationKey.get(eq.equation_key) || []
        for (const task of tasks) {
          pushMediaIds(extractTaskMediaIds(task))
        }
      }
    }

    for (const child of node.children || []) {
      walkPhaseNode(child)
    }
  }

  walkPhaseNode(root)
  return orderedIds
}

const flowSlideshowMediaIds = computed(() => collectFlowMediaIds())
let stopFlowSlideshowListWatch: WatchStopHandle | null = null

function exitSlideshow(options?: { saveContext?: boolean }) {
  stopFlowSlideshowListWatch?.()
  stopFlowSlideshowListWatch = null
  exitBaseSlideshow(options)
}

function openFlowMediaSlideshow(mediaId: number, options?: { mediaIds?: number[]; startIndex?: number }) {
  const seedIds = Array.isArray(options?.mediaIds)
    ? Array.from(new Set(options.mediaIds.filter((id) => Number.isFinite(id))))
    : []
  const fallbackIds = ref<number[]>(seedIds)
  const itemCache = new Map<number, any>()
  const locallyRemovedIds = ref<Set<number>>(new Set())
  const cacheVersion = ref(0)
  const notifyCacheChanged = () => { cacheVersion.value++ }
  const currentIds = computed(() => {
    void cacheVersion.value
    const ids = flowSlideshowMediaIds.value.slice()
    for (const id of fallbackIds.value) {
      if (!ids.includes(id)) ids.push(id)
    }
    if (locallyRemovedIds.value.size === 0) return ids
    return ids.filter((id) => !locallyRemovedIds.value.has(id))
  })
  const startIds = currentIds.value
  const optionStartIndex = typeof options?.startIndex === 'number' ? options.startIndex : -1
  const startIndex = startIds.indexOf(mediaId)
  if (startIndex === -1) fallbackIds.value = [mediaId]
  if (currentIds.value.length === 0) return

  const resolvedStartIndex = startIndex >= 0 ? startIndex : optionStartIndex
  const clampedStartIndex = Math.max(0, Math.min(Math.max(resolvedStartIndex, 0), currentIds.value.length - 1))
  const mediaList = {
    totalCount: computed(() => currentIds.value.length),
    effectiveTotal: computed(() => currentIds.value.length),
    getItem(index: number) {
      void cacheVersion.value
      const id = currentIds.value[index]
      if (!Number.isFinite(id)) return null
      return itemCache.get(id) || null
    },
    async ensureItemLoaded(index: number) {
      const id = currentIds.value[index]
      if (!Number.isFinite(id) || itemCache.has(id)) return
      try {
        itemCache.set(id, await getMediaItem(id, { includeTrashed: true }))
      } catch {
        itemCache.set(id, {
          id,
          file_hash: null,
          _placeholder: true,
        })
      }
      notifyCacheChanged()
    },
    async loadPage(pageNumber: number, pageSize: number) {
      const start = pageNumber * pageSize
      const pageIds = currentIds.value.slice(start, start + pageSize)

      return await Promise.all(pageIds.map(async (id) => {
        if (itemCache.has(id)) return itemCache.get(id)
        try {
          const item = await getMediaItem(id, { includeTrashed: true })
          itemCache.set(id, item)
          notifyCacheChanged()
          return item
        } catch {
          const placeholder = {
            id,
            file_hash: null,
            _placeholder: true,
          }
          itemCache.set(id, placeholder)
          notifyCacheChanged()
          return placeholder
        }
      }))
    },
    findIndex(targetMediaId: number) {
      return currentIds.value.indexOf(targetMediaId)
    },
    removeItem(targetMediaId: number) {
      locallyRemovedIds.value = new Set([...locallyRemovedIds.value, targetMediaId])
      itemCache.delete(targetMediaId)
      notifyCacheChanged()
    },
    removeItems(targetMediaIds: number[]) {
      locallyRemovedIds.value = new Set([...locallyRemovedIds.value, ...targetMediaIds])
      for (const id of targetMediaIds) itemCache.delete(id)
      notifyCacheChanged()
    },
  }

  enterSlideshow({
    totalCount: currentIds.value.length,
    startIndex: clampedStartIndex,
    mediaList,
    randomized: false,
    randomSeed: null,
  })

  stopFlowSlideshowListWatch?.()
  stopFlowSlideshowListWatch = watch(currentIds, (ids) => {
    if (!slideshowState.active || slideshowState.mediaList !== mediaList) return
    slideshowState.totalCount = ids.length
    if (ids.length === 0) exitSlideshow()
  })
}

provide(flowMediaSlideshowKey, {
  open: openFlowMediaSlideshow,
})

// --- Control strip ---
const editingName = ref(false)
const editingNameValue = ref('')
const nameInputEl = ref<HTMLInputElement | null>(null)

function startEditName() {
  editingNameValue.value = flow.value?.name || ''
  editingName.value = true
  nextTick(() => nameInputEl.value?.focus())
}
function cancelEditName() { editingName.value = false }
async function saveName() {
  const name = editingNameValue.value.trim()
  editingName.value = false
  if (!flow.value) return
  if (name === (flow.value.name || '')) return
  try { await state.updateMetadata({ name }) } catch (err) { reportActionError("Couldn't update flow.", err) }
}

const showStartButton  = computed(() => !flow.value?.execution_state || flow.value.execution_state === 'idle')
const showResumeButton = computed(() => flow.value?.execution_state === 'paused')
const showPauseButton  = computed(() => flow.value?.execution_state === 'running')

// "All branches blocked" — the flow is running, has failures, and nothing
// is actively making forward progress (no pending, no computing, no HITL
// awaiting input). The user must intervene (resolve an error task, edit the
// flow via chat, or pause) to unstick it.
const allBlocked = computed<boolean>(() => {
  const summary = state.phaseTree.value?.root?.status_summary
  if (!summary) return false
  const failed = summary['failed'] || 0
  if (failed <= 0) return false
  const pending = summary['pending'] || 0
  const computing = summary['computing'] || 0
  const awaiting = summary['awaiting_input'] || 0
  return pending === 0 && computing === 0 && awaiting === 0
})

const parentName = ref<string | null>(null)

async function resolveParentName() {
  parentName.value = null
  const pid = flow.value?.parent_id
  if (!pid) return
  try {
    const parent = await api.getFlow(pid)
    parentName.value = parent.name || `Flow #${pid}`
  } catch { parentName.value = `Flow #${pid}` }
}
watch(() => flow.value?.parent_id, () => resolveParentName(), { immediate: true })

function openParent() {
  if (flow.value?.parent_id) router.push({ name: 'flow', params: { id: String(flow.value.parent_id) } })
}

// --- Copies dropdown ---
// Flat list of child flows (parent_id == this flow). Loaded eagerly on
// flow change so we can hide the pill when there are zero copies, and
// refreshed on flow_created / flow_deleted WS events.
const copies = ref<Flow[]>([])
const copiesLoading = ref(false)
const copiesOpen = ref(false)
const copiesRootEl = ref<HTMLElement | null>(null)

async function loadCopies() {
  if (!flow.value) { copies.value = []; return }
  copiesLoading.value = true
  try {
    copies.value = await api.listFlows({ parent_id: flow.value.id })
  } catch { copies.value = [] }
  finally { copiesLoading.value = false }
}

function toggleCopies() {
  copiesOpen.value = !copiesOpen.value
}

function openCopy(c: Flow) {
  copiesOpen.value = false
  router.push({ name: 'flow', params: { id: String(c.id) } })
}

function copyStateBadge(state: string): string {
  const bucket = state === 'running' ? 'running' : state === 'paused' ? 'paused' : 'queued'
  return `${bgClass(bucket)} ${textClass(bucket)}`
}

function onDocumentClick(e: MouseEvent) {
  const target = e.target
  if (!(target instanceof Node)) return
  if (copiesOpen.value) {
    const root = copiesRootEl.value
    if (root && !root.contains(target)) copiesOpen.value = false
  }
  if (showMenu.value) {
    const root = menuContainerRef.value
    if (root && !root.contains(target)) showMenu.value = false
  }
  if (showChatMenu.value) {
    const root = chatMenuContainerRef.value
    if (root && !root.contains(target)) showChatMenu.value = false
  }
}

onMounted(() => document.addEventListener('click', onDocumentClick))
onUnmounted(() => {
  document.removeEventListener('click', onDocumentClick)
  stopFlowSlideshowListWatch?.()
  stopFlowSlideshowListWatch = null
})

// --- 3-dot menu ---
const showMenu = ref(false)
const menuContainerRef = ref<HTMLElement | null>(null)

function toggleMenu() {
  showMenu.value = !showMenu.value
}

function handleRename() {
  showMenu.value = false
  startEditName()
}

function handleShowCodeIntroModal() {
  showMenu.value = false
  showCodeIntroModal.value = true
}

async function handleReparseFlow() {
  showMenu.value = false
  await doReparseFlow()
}

async function handleClearFlow() {
  showMenu.value = false
  await doClearFlow()
}

async function handleDelete() {
  showMenu.value = false
  if (!flow.value) return
  const id = flow.value.id
  try {
    await state.remove()
  } catch (err) {
    console.error('Failed to delete flow:', err)
    addToast('Failed to delete flow', 'error', 5000)
    return
  }
  router.push({ name: 'flows' })
  addToast('Deleted 1 flow', 'info', 5000, {
    label: 'Undo',
    onClick: async () => {
      try {
        await api.restoreFlow(id)
      } catch (err) {
        console.error('Failed to restore flow:', err)
        addToast('Failed to restore flow', 'error', 5000)
      }
    }
  })
}

// --- Chat menu (sessions + panel visibility) ---
type FlowChatSession = { id: number; name: string; created_at: string; updated_at: string }

const showChatMenu = ref(false)
const chatMenuContainerRef = ref<HTMLElement | null>(null)
const flowChatSessions = ref<FlowChatSession[]>([])
const loadingChatSessions = ref(false)
const chatSessionsError = ref(false)
const creatingChatSession = ref(false)

// Below the menu/session refs it resets: with `immediate`, the callback runs
// at the watch() call itself, so everything it touches must already exist.
watch(() => flow.value?.id, (id) => {
  copiesOpen.value = false
  showMenu.value = false
  showChatMenu.value = false
  flowChatSessions.value = []
  if (id) loadCopies()
  else copies.value = []
}, { immediate: true })

async function loadChatSessions() {
  if (!flow.value) return
  loadingChatSessions.value = true
  chatSessionsError.value = false
  try {
    const base = getApiBase()
    const response = await axios.get(`${base}/chats`, {
      params: { flow_id: flow.value.id, page: 1, page_size: 50 }
    })
    flowChatSessions.value = (response.data?.items || []) as FlowChatSession[]
  } catch (err) {
    console.error('Failed to load chat sessions:', err)
    chatSessionsError.value = true
  } finally {
    loadingChatSessions.value = false
  }
}

function toggleChatMenu() {
  showChatMenu.value = !showChatMenu.value
  if (showChatMenu.value) loadChatSessions()
}

async function handleNewChatSession() {
  if (creatingChatSession.value) return
  if (!flow.value) return
  creatingChatSession.value = true
  try {
    const base = getApiBase()
    const created = await axios.post(`${base}/chats`, { flow_id: flow.value.id })
    const newId = created.data?.id
    if (newId) {
      router.replace({ query: { ...route.query, chat: String(newId) } })
      chatPanelOpen.value = true
    }
    showChatMenu.value = false
  } catch (err) {
    reportActionError("Couldn't create chat.", err)
  } finally {
    creatingChatSession.value = false
  }
}

function handleSwitchChatSession(chatId: number) {
  if (chatId !== flowChatId.value) {
    router.replace({ query: { ...route.query, chat: String(chatId) } })
    chatPanelOpen.value = true
  }
  showChatMenu.value = false
}

function handleToggleChatPanel() {
  chatPanelOpen.value = !chatPanelOpen.value
  showChatMenu.value = false
}

function sessionDisplayName(session: FlowChatSession): string {
  const trimmed = (session.name || '').trim()
  if (trimmed) return trimmed
  try {
    const d = new Date(session.created_at)
    return `Session · ${formatDate(d)}`
  } catch {
    return 'Untitled session'
  }
}

function formatSessionTime(iso: string): string {
  const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86400000)
  return days === 1 ? 'yesterday' : formatRelativeShort(iso)
}

// --- Execution controls ---
async function doPlay() {
  try {
    if (flow.value?.execution_state === 'paused') {
      await state.resume()
    } else {
      await state.start()
    }
  } catch {
    // Error is surfaced via programLoadError in PhaseTree — no need to re-throw
  }
}
async function doPause() {
  try { await state.pause() } catch (err: any) { reportActionError("Couldn't pause flow.", err) }
}

// --- Invalidation ---
async function doInvalidateEquation(key: string) {
  try { await state.invalidateEquation(key) } catch (err) { reportActionError("Couldn't update flow.", err) }
}
async function doInvalidatePhase(path: string[]) {
  try { await state.invalidatePhase(path) } catch (err) { reportActionError("Couldn't update flow.", err) }
}
async function doReselectEquation(key: string, resolution: any) {
  try { await state.reselectEquation(key, resolution) } catch (err) { reportActionError("Couldn't update flow.", err) }
}

// --- Task resolution ---
async function onResolveTask(task: FlowTask, resolution: any) {
  try {
    await state.resolveTask(task.task_id, resolution)
  } catch { /* Task state reports the failure and restores the task. */ }
}
async function onResolveErrorTask(task: FlowTask, action: string, value?: any) {
  try {
    await state.resolveErrorTask(task.task_id, action, value)
  } catch { /* Task state reports the failure and restores the task. */ }
}

// --- Slideshow approval context ---
// When the slideshow is open inside a flow, surface the approve task
// (or completed approve equation) for the currently displayed media so
// the slideshow can render its floating Approve / Replace / Unapprove
// bar. The approve equation's own result_media_ids may be empty, so we
// trace the candidate via its first dependency (the upstream producer).
type SlideshowApprovalState = 'awaiting' | 'approved' | 'pending' | 'failed'
interface SlideshowApprovalCtx {
  state: SlideshowApprovalState
  task: FlowTask | null
  approveEquationKey: string
  replaceEquationKey: string | null
}

const slideshowApprovalContext = computed<SlideshowApprovalCtx | null>(() => {
  if (!slideshowState.active) return null
  const mid = slideshowState.currentMediaId
  if (typeof mid !== 'number' || !Number.isFinite(mid)) return null

  for (const task of state.tasks.value) {
    if (task.task_type !== 'approve' || task.status !== 'pending') continue
    if (!extractTaskMediaIds(task).includes(mid)) continue
    const eq = state.equationsByKey.value.get(task.equation_key)
    return {
      state: eq?.status === 'failed' ? 'failed' : 'awaiting',
      task,
      approveEquationKey: task.equation_key,
      replaceEquationKey: eq?.dependencies?.[0] ?? null,
    }
  }

  for (const eq of state.equationsByKey.value.values()) {
    if (eq.equation_type !== 'hitl' || eq.hitl_kind !== 'approve') continue
    const upstreamKey = eq.dependencies?.[0]
    const upstream = upstreamKey ? state.equationsByKey.value.get(upstreamKey) : null
    const candidateIds = upstream?.result_media_ids ?? eq.result_media_ids ?? []
    if (!candidateIds.includes(mid)) continue
    if (eq.status === 'failed') {
      return {
        state: 'failed',
        task: null,
        approveEquationKey: eq.equation_key,
        replaceEquationKey: slotWrapperKeyForApprove(eq.equation_key) ?? upstreamKey ?? null,
      }
    }
    if (eq.status === 'completed' && eq.result !== false) {
      return {
        state: 'approved',
        task: null,
        approveEquationKey: eq.equation_key,
        replaceEquationKey: slotWrapperKeyForApprove(eq.equation_key) ?? upstreamKey ?? null,
      }
    }
    return {
      state: 'awaiting',
      task: null,
      approveEquationKey: eq.equation_key,
      replaceEquationKey: upstreamKey ?? null,
    }
  }

  return null
})

// ↑/W approves and moves on, ↓/S replaces; on an approved one ↑ moves on and
// ↓ unapproves. Without an approval the slideshow keeps its own keys.
function slideshowApprovalKey(key: string, { next }: { next: () => void }) {
  const action = flowActionForKey(key, slideshowApprovalContext.value?.state)
  if (action === 'approve') { void onSlideshowApprove(); next(); return { text: 'Approved', tone: 'text-blue-400' } }
  if (action === 'next') { next(); return true }
  if (action === 'replace') { void onSlideshowReject(); return 'Replacing' }
  if (action === 'unapprove') { void onSlideshowUnapprove(); return 'Unapproved' }
  return null
}
async function onSlideshowApprove() {
  const ctx = slideshowApprovalContext.value
  if (!ctx) return
  try {
    if (ctx.task) {
      await state.resolveTask(ctx.task.task_id, true)
    } else if (ctx.state === 'awaiting') {
      await state.reselectEquation(ctx.approveEquationKey, true)
    }
  }
  catch (err) { if (!ctx.task) reportActionError("Couldn't approve.", err) }
}
function slotWrapperKeyForApprove(approveEquationKey: string): string | null {
  const slash = approveEquationKey.lastIndexOf('/')
  return slash > 0 ? approveEquationKey.slice(0, slash) : null
}
async function onSlideshowReject() {
  const ctx = slideshowApprovalContext.value
  if (!ctx) return
  try {
    if (ctx.task) {
      await state.resolveTask(ctx.task.task_id, false)
    } else if (ctx.replaceEquationKey) {
      await state.invalidateEquation(ctx.replaceEquationKey)
    }
  }
  catch (err) { if (!ctx.task) reportActionError("Couldn't reject.", err) }
}
async function onSlideshowUnapprove() {
  const ctx = slideshowApprovalContext.value
  if (!ctx?.approveEquationKey) return
  try { await state.invalidateEquation(ctx.approveEquationKey) }
  catch (err) { reportActionError("Couldn't clear approval.", err) }
}

// --- Input form ---
const submittingInputs = ref(false)
const inputFormRef = ref<InstanceType<typeof FlowInputForm> | null>(null)
const inputsDirty = ref(false)
const inputsValid = ref(true)
// A finished flow (same status the header shows) collapses its inputs to a
// summary; the user opens the form with "Edit inputs". Unsaved edits keep it open.
const inputsOpen = ref(false)
const inputsFinished = computed(() => flowStatusLabel.value === 'Done')
// The form stays open while it still needs the person: the flow has not run
// yet (no step has completed) or the form is invalid (a required input is empty).
const flowHasRun = computed(() => {
  for (const eq of state.equationsByKey.value.values()) {
    if (eq.status === 'completed' || eq.status === 'failed') return true
  }
  return false
})
const inputsNeeded = computed(() => !flowHasRun.value || !inputsValid.value)
const inputsCollapsed = computed(() => inputsFinished.value && !inputsNeeded.value && !inputsOpen.value && !inputsDirty.value)
watch(flowId, () => { inputsOpen.value = false })
const INPUTS_SUMMARY_MAX = 4
function summarizeInputValue(v: unknown): string {
  if (v == null || v === '') return ''
  if (Array.isArray(v)) {
    if (v.length === 0) return ''
    return v.every((x) => x == null || typeof x !== 'object') ? v.join(', ') : `${v.length} items`
  }
  if (typeof v === 'boolean') return v ? 'Yes' : 'No'
  if (typeof v === 'object') return ''
  return String(v).replace(/\s+/g, ' ').trim()
}
const inputsSummaryAll = computed(() => {
  const schema = (flow.value?.input_schema || {}) as Record<string, any>
  const vals = (flow.value?.inputs || {}) as Record<string, any>
  const valueOf = (k: string) => vals[k] !== undefined ? vals[k] : schema[k]?.default
  const rows: { key: string; label: string; value: string; mono: boolean }[] = []
  const pairedSize = 'width' in schema && 'height' in schema
  for (const [key, def] of Object.entries(schema)) {
    if (pairedSize && key === 'height') continue
    if (pairedSize && key === 'width') {
      const w = summarizeInputValue(valueOf('width'))
      const h = summarizeInputValue(valueOf('height'))
      if (w && h) rows.push({ key, label: 'Resolution', value: `${w} × ${h}`, mono: true })
      continue
    }
    const value = summarizeInputValue(valueOf(key))
    if (!value) continue
    const d = (def && typeof def === 'object' ? def : {}) as Record<string, any>
    const spaced = key.replace(/_+/g, ' ').replace(/([a-z])([A-Z])/g, '$1 $2').trim()
    const label = d['x-label'] || d.display_name || d.label || (spaced.charAt(0).toUpperCase() + spaced.slice(1).toLowerCase())
    // Facts read in mono (seeds, sizes, counts); names and prose stay UI sans.
    const raw = valueOf(key)
    const mono = typeof raw === 'number' || d.type === 'integer' || d.type === 'number'
    rows.push({ key, label: String(label), value, mono })
  }
  return rows
})
const inputsSummaryRows = computed(() => inputsSummaryAll.value.slice(0, INPUTS_SUMMARY_MAX))
const inputsSummaryMore = computed(() => Math.max(0, inputsSummaryAll.value.length - INPUTS_SUMMARY_MAX))
const hasInputFields = computed(() => {
  const schema = flow.value?.input_schema
  return !!schema && Object.keys(schema).length > 0
})
const showFlowEmptyState = computed(() => {
  if (state.loadError.value || state.programLoadError.value || state.loading.value) return false
  const root = state.phaseTree.value?.root
  if (!root) return false
  return (root.equation_keys?.length ?? 0) === 0 && (root.children?.length ?? 0) === 0
})
const programAttentionError = computed(() => state.phaseTree.value?.load_error || state.programLoadError.value || null)
const failedRuntimeEquations = computed<FlowEquation[]>(() =>
  Array.from(state.equationsByKey.value.values()).filter((eq) => eq.status === 'failed'),
)
const runtimeAttentionError = computed(() => {
  const failed = failedRuntimeEquations.value
  if (failed.length === 0) return null
  const firstWithError = failed.find((eq) => !!eq.error) || failed[0]
  const parsed = parseFlowError(firstWithError.error)
  const stepName = firstWithError.display_name || firstWithError.phase_path?.slice(-1)[0] || 'step'
  return {
    category: parsed?.category || 'runtime_error',
    message: parsed?.message || `${stepName} failed. Ask the assistant to inspect the failed step and update the flow.`,
    suggestion: null,
    failedCount: failed.length,
  }
})
const attentionError = computed(() => programAttentionError.value || runtimeAttentionError.value)
const attentionErrorSource = computed<'build' | 'runtime'>(() => programAttentionError.value ? 'build' : 'runtime')
const showFlowAttentionBanner = computed(() => !!attentionError.value || allBlocked.value)

function resetInputsToDefaults() {
  showMenu.value = false
  inputFormRef.value?.resetToDefaults()
}

async function onInputSubmit(values: Record<string, any>) {
  if (!flow.value) return
  submittingInputs.value = true
  try {
    await state.updateMetadata({ inputs: values })
  } catch (err) {
    reportActionError("Couldn't save inputs.", err)
  } finally {
    submittingInputs.value = false
  }
}

// Workflow-view single-field input edit: the inspect panel emits a partial
// values map (one key for the selected flow_input node). Merge it onto the
// flow's existing inputs so the other fields keep their values, then write
// the whole blob back the same way the steps-view form does.
async function onPanelInputUpdate(partial: Record<string, any>) {
  if (!flow.value) return
  const merged = { ...(flow.value.inputs || {}), ...partial }
  submittingInputs.value = true
  try {
    await state.updateMetadata({ inputs: merged })
  } catch (err) {
    reportActionError("Couldn't save input.", err)
  } finally {
    submittingInputs.value = false
  }
}

// --- Copy ---
const copying = ref(false)

async function doCopy() {
  if (!flow.value) return
  showMenu.value = false
  copying.value = true
  try {
    const copy = await state.fork(flow.value.inputs || {})
    router.push({ name: 'flow', params: { id: String(copy.id) } })
  } catch (err) {
    reportActionError("Couldn't copy flow.", err)
  } finally {
    copying.value = false
  }
}

const isDev = devModeRef
const reparsingFlow = ref(false)
const clearingFlow = ref(false)
const codeViewRef = ref<InstanceType<typeof FlowCodeView> | null>(null)
const codeDirty = ref(false)
const savingCode = ref(false)
const programCodeDraft = ref('')
const showCodeIntroModal = ref(false)

const codeErrors = useFlowCodeErrors(state.programLoadError, state.equations)
const selectedCodeErrorId = ref<string | null>(null)

const selectedCodeError = computed(() =>
  codeErrors.value.find((e) => e.id === selectedCodeErrorId.value) ?? null,
)

const codeErrorLines = computed(() => {
  const err = selectedCodeError.value
  return err && err.line ? [err.line] : []
})

// Drop a stale selection when the underlying error list changes (flow
// rebuilt, fix landed, etc.) so the editor doesn't keep highlighting a
// vanished error.
watch(codeErrors, (next) => {
  if (selectedCodeErrorId.value && !next.some((e) => e.id === selectedCodeErrorId.value)) {
    selectedCodeErrorId.value = null
  }
}, { deep: false })

function onSelectCodeError(id: string) {
  if (selectedCodeErrorId.value === id) {
    selectedCodeErrorId.value = null
    return
  }
  selectedCodeErrorId.value = id
  const err = codeErrors.value.find((e) => e.id === id)
  if (err?.line) codeViewRef.value?.scrollToLine(err.line)
}

function getProgramDraftKey(rid = flowId.value) {
  return rid ? makeStorageKey('flow', rid, 'program_draft') : null
}

const DRAFT_SYNC_DELAY_MS = 1000

function getCodeIntroKey() {
  return makeStorageKey('flow', 'code_intro_seen')
}

function getStoredProgramDraft(rid = flowId.value): string | null {
  const key = getProgramDraftKey(rid)
  if (!key) return null
  try {
    return syncedStorage.getItem(key)
  } catch {
    return null
  }
}

function clearStoredProgramDraft(rid = flowId.value) {
  const key = getProgramDraftKey(rid)
  if (!key) return
  try { syncedStorage.removeItem(key) } catch {}
}

function handleCodeDraftUpdate(next: string) {
  programCodeDraft.value = next
  const key = getProgramDraftKey()
  if (!key) return
  try {
    if (next !== programCode.value) syncedStorage.setItem(key, next, { delayMs: DRAFT_SYNC_DELAY_MS })
    else syncedStorage.removeItem(key)
  } catch {}
}

function revertCodeEdit() {
  clearStoredProgramDraft()
  programCodeDraft.value = programCode.value
  codeViewRef.value?.revertToOriginal()
  codeDirty.value = false
}

function dismissCodeIntro() {
  showCodeIntroModal.value = false
  try { syncedStorage.setItem(getCodeIntroKey(), 'true') } catch {}
}

function showCodeIntroIfNeeded() {
  try {
    if (syncedStorage.getItem(getCodeIntroKey()) === 'true') return
  } catch {}
  showCodeIntroModal.value = true
}

async function saveCodeEdit() {
  if (!flowId.value || !codeViewRef.value) return
  const next = codeViewRef.value.getCurrentCode()
  if (savingCode.value || next === programCode.value) return
  savingCode.value = true
  try {
    const result = await api.updateProgramCode(flowId.value, next)
    programCode.value = next
    programCodeDraft.value = next
    clearStoredProgramDraft()
    codeDirty.value = false
    // Reload the phase tree so the editor stays in sync with the rebuilt graph.
    await state.loadAll()
    if (result.load_error) {
      const msg = result.load_error.message || 'Flow failed to compile'
      addToast(`Saved, but: ${msg}`, 'error', 8000)
    }
  } catch (err) {
    console.error('Save program failed:', err)
    addToast('Failed to save program.py', 'error', 5000)
  } finally {
    savingCode.value = false
  }
}

async function doReparseFlow() {
  reparsingFlow.value = true
  try {
    await state.reparse()
    if (viewMode.value === 'code') await loadProgramCode()
  } catch (err) {
    reportActionError("Couldn't reparse flow.", err)
  } finally {
    reparsingFlow.value = false
  }
}

async function doClearFlow() {
  clearingFlow.value = true
  try {
    await state.clear()
    focusedTaskId.value = null
    clearStoredProgramDraft()
    programCode.value = ''
    programCodeDraft.value = ''
    if (viewMode.value === 'code') await loadProgramCode()
  } catch (err) {
    reportActionError("Couldn't clear flow.", err)
  } finally {
    clearingFlow.value = false
  }
}

// --- Phase tree view mode ---
type FlowViewMode = 'compact' | 'graph' | 'code'
const VIEW_MODE_KEY = 'flow.viewMode'
const _storedViewMode = localStorage.getItem(VIEW_MODE_KEY)
const viewMode = ref<FlowViewMode>(
  _storedViewMode === 'graph' || _storedViewMode === 'debug' ? 'graph'
  : _storedViewMode === 'code' ? 'code'
  : 'compact'
)
function toggleViewMode() {
  viewMode.value = viewMode.value === 'compact' ? 'graph' : 'compact'
  try { localStorage.setItem(VIEW_MODE_KEY, viewMode.value) } catch {}
}
function setViewMode(mode: FlowViewMode) {
  viewMode.value = mode
  try { localStorage.setItem(VIEW_MODE_KEY, mode) } catch {}
  if (mode === 'code') {
    showCodeIntroIfNeeded()
    loadProgramCode()
  }
}

// Graph view: collapse foreach iterations into a single super-node (default)
// vs. render every iteration's equations as raw dagre nodes.
const GRAPH_COLLAPSE_KEY = 'flow.graphCollapseForeach'
const graphCollapseForeach = ref<boolean>(
  localStorage.getItem(GRAPH_COLLAPSE_KEY) !== 'false',
)
watch(graphCollapseForeach, (v) => {
  try { localStorage.setItem(GRAPH_COLLAPSE_KEY, String(v)) } catch {}
})

// --- Program code (dev/code view) ---
const programCode = ref('')
const programCodeLoading = ref(false)
let programCodeLoadSeq = 0
async function loadProgramCode() {
  if (!flowId.value) return
  const seq = ++programCodeLoadSeq
  const rid = flowId.value
  programCodeLoading.value = true
  try {
    const code = await api.getProgramCode(flowId.value)
    if (seq === programCodeLoadSeq) {
      programCode.value = code
      programCodeDraft.value = getStoredProgramDraft(rid) ?? code
    }
  } catch {
    if (seq === programCodeLoadSeq) {
      programCode.value = ''
      programCodeDraft.value = getStoredProgramDraft(rid) ?? ''
    }
  } finally {
    if (seq === programCodeLoadSeq) programCodeLoading.value = false
  }
}
watch([viewMode, flowId], ([mode]) => {
  if (mode === 'code') {
    showCodeIntroIfNeeded()
    loadProgramCode()
  }
}, { immediate: true })
// Reload when program hash changes (agent wrote a new program)
watch(() => state.flow.value?.program_hash, () => {
  if (viewMode.value === 'code') loadProgramCode()
})

// --- Chat sidebar (embedded ChatView scoped to this flow) ---
// Open by default — a non-technical user needs the chat visible to understand
// that they drive the flow through conversation.
// Phones: the chat panel is a full-screen overlay, so it starts closed.
const chatPanelOpen = ref(!isCompact.value)
// The transcript needs room to read before the inputs form gets any: below
// CHAT_MIN_WIDTH the bubbles turn into slivers, so that is the floor for both
// the default and a dragged width.
const CHAT_DEFAULT_WIDTH = 520
const CHAT_MIN_WIDTH = 440
const CHAT_MAX_WIDTH = 760
// The steps column keeps at least this much, so a narrow window squeezes the
// chat toward its floor before the steps column goes below it.
const STEPS_MIN_WIDTH = 480
const chatPanelWidth = ref(CHAT_DEFAULT_WIDTH)

function getChatPanelOpenKey(rid: string) {
  return makeStorageKey('flow', rid, 'chat_panel_open')
}

function getChatPanelWidthKey(rid: string) {
  return makeStorageKey('flow', rid, 'chat_panel_width')
}

watch(flowId, (rid) => {
  if (!rid) return
  const openStored = localStorage.getItem(getChatPanelOpenKey(rid))
  chatPanelOpen.value = openStored === null ? true : openStored === 'true'
  const widthStored = localStorage.getItem(getChatPanelWidthKey(rid))
  if (widthStored !== null) {
    const parsed = Number(widthStored)
    if (Number.isFinite(parsed)) {
      chatPanelWidth.value = Math.min(CHAT_MAX_WIDTH, Math.max(CHAT_MIN_WIDTH, parsed))
    }
  }
}, { immediate: true })

watch(chatPanelOpen, (val) => {
  const rid = flowId.value
  if (!rid) return
  localStorage.setItem(getChatPanelOpenKey(rid), String(val))
})

watch(chatPanelWidth, (val) => {
  const rid = flowId.value
  if (!rid) return
  localStorage.setItem(getChatPanelWidthKey(rid), String(val))
})
let stopActiveChatResize: (() => void) | null = null

function startChatResize(e: MouseEvent) {
  e.preventDefault()
  stopActiveChatResize?.()
  const startX = e.clientX
  const startWidth = chatPanelWidth.value
  const previousUserSelect = document.body.style.userSelect
  const previousCursor = document.body.style.cursor
  document.body.style.userSelect = 'none'
  document.body.style.cursor = 'col-resize'
  window.getSelection()?.removeAllRanges()

  function onMove(ev: MouseEvent) {
    ev.preventDefault()
    const delta = startX - ev.clientX
    chatPanelWidth.value = Math.min(CHAT_MAX_WIDTH, Math.max(CHAT_MIN_WIDTH, startWidth + delta))
  }
  function onUp() {
    document.body.style.userSelect = previousUserSelect
    document.body.style.cursor = previousCursor
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onUp)
    stopActiveChatResize = null
  }
  stopActiveChatResize = onUp
  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onUp)
}
onUnmounted(() => stopActiveChatResize?.())
const flowChatId = ref<number | null>(null)
const chatLoading = ref(false)
const chatError = ref(false)

// Share the chat scope with phase-tree rows so they can attach references
// without each row getting a chat-id prop threaded through four components.
provide(FLOW_CHAT_ID_KEY, flowChatId)

function toggleChatPanel() { chatPanelOpen.value = !chatPanelOpen.value }

let chatLoad = 0
async function ensureFlowChat() {
  if (!flow.value) return
  const rid = flow.value.id
  const load = ++chatLoad
  const requestedChat = Number(route.query.chat)
  chatLoading.value = true
  chatError.value = false
  try {
    const base = getApiBase()
    let chatId: number | undefined
    if (Number.isSafeInteger(requestedChat) && requestedChat > 0) {
      const requested = await axios.get(`${base}/chats/${requestedChat}`)
      if (requested.data?.flow_id === rid) chatId = requestedChat
    }
    if (!chatId) {
      const list = await axios.get(`${base}/chats`, { params: { flow_id: rid, page: 1, page_size: 1 } })
      chatId = list.data?.items?.[0]?.id
    }
    if (!chatId) {
      const created = await axios.post(`${base}/chats`, { flow_id: rid })
      chatId = created.data?.id
    }
    if (load !== chatLoad) return
    flowChatId.value = chatId ? Number(chatId) : null
    if (!flowChatId.value) chatError.value = true
  } catch (err) {
    if (load !== chatLoad) return
    console.error('Failed to open flow chat:', err)
    chatError.value = true
  } finally {
    if (load === chatLoad) chatLoading.value = false
  }
}

// Resolve both flow navigation and a requested chat session within the same flow.
watch([() => flow.value?.id, () => route.query.chat], ([rid]) => {
  chatLoad++
  flowChatId.value = null
  chatError.value = false
  if (rid != null) {
    if (route.query.chat) chatPanelOpen.value = true
    ensureFlowChat()
  }
}, { immediate: true })

function openChatForEdit(_task: FlowTask) {
  chatPanelOpen.value = true
}

// --- Ask-the-agent-to-fix flow ---
// Posts the current build error into the flow-scoped chat so the agent
// sees it as a fresh user message and loops on it. The chat panel is opened
// (it should already be, by default) and the existing embedded ChatView
// stream shows the agent's response. We send via /chats/{id}/items rather
// than typing into the input box so this works even if the chat isn't
// currently focused.
const fixingWithAgent = ref(false)

// Agent-running signal for the flow-scoped chat. We watch WS events for
// this chat id so the phase tree can render a soft "working on it" banner
// while the agent is iterating, instead of the red "not ready" alert.
const agentRunningInChat = ref(false)
const agentBusy = computed(() => agentRunningInChat.value || fixingWithAgent.value)

const { on: onWs } = useWebSocket()
let offAgentStarted: (() => void) | null = null
let offAgentStopped: (() => void) | null = null
let offWsDisconnected: (() => void) | null = null
let offWsReconnected: (() => void) | null = null
let offFlowCreated: (() => void) | null = null
let offFlowDeleted: (() => void) | null = null

async function syncFlowAgentStatus() {
  if (flowChatId.value == null) {
    agentRunningInChat.value = false
    return
  }
  try {
    const base = getApiBase()
    const response = await fetch(`${base}/chats/${flowChatId.value}/plan-status`)
    if (!response.ok) return
    const data = await response.json()
    agentRunningInChat.value = Boolean(data?.has_plan && data?.status === 'running' && !data?.is_stale)
  } catch (error) {
    console.error('Failed to sync flow agent status:', error)
  }
}

onMounted(() => {
  offAgentStarted = onWs('agent_started', (data: any) => {
    if (flowChatId.value != null && data?.chat_id === flowChatId.value) {
      agentRunningInChat.value = true
    }
  })
  offAgentStopped = onWs('agent_stopped', (data: any) => {
    if (flowChatId.value != null && data?.chat_id === flowChatId.value) {
      agentRunningInChat.value = false
    }
  })
  offWsDisconnected = onWs('websocket_disconnected', () => {
    if (!mobileRecoveryEnabled) agentRunningInChat.value = false
  })
  offWsReconnected = onWs('websocket_reconnected', () => {
    syncFlowAgentStatus()
  })
  // Keep the Copies (N) header dropdown in sync as children appear or
  // disappear. New copies are only added as children of the current flow;
  // deletes can affect this flow's children regardless of which view
  // triggered them, so reload unconditionally.
  offFlowCreated = onWs('flow_created', (data: any) => {
    const parentId = data?.flow?.parent_id
    if (flow.value && parentId === flow.value.id) loadCopies()
  })
  offFlowDeleted = onWs('flow_deleted', () => {
    if (flow.value) loadCopies()
  })
})
onUnmounted(() => {
  offAgentStarted?.()
  offAgentStopped?.()
  offWsDisconnected?.()
  offWsReconnected?.()
  offFlowCreated?.()
  offFlowDeleted?.()
})

// Switching flows (and thus chats) clears the running flag; the next
// agent_started for the new chat will flip it back on.
watch(flowChatId, () => {
  agentRunningInChat.value = false
  syncFlowAgentStatus()
})

async function askAgentToFix(_loadError: { category: string; message: string; suggestion?: string | null }) {
  chatPanelOpen.value = true
  if (!flow.value) return
  if (flowChatId.value == null) {
    await ensureFlowChat()
    if (flowChatId.value == null) return
  }
  fixingWithAgent.value = true
  try {
    const base = getApiBase()
    // Deliberately short and jargon-free — the assistant sees the real build
    // error via analyze_flow, so we don't need to echo technical details
    // into the user-visible chat stream.
    const messageText = "This flow isn't building — please take a look and fix it."
    await axios.post(`${base}/chats/${flowChatId.value}/items`, {
      item_type: 'user_message',
      message_text: messageText,
    })
  } catch (err) {
    reportActionError("Couldn't send.", err)
  } finally {
    fixingWithAgent.value = false
  }
}

async function handleAttentionFix() {
  if (programAttentionError.value) {
    await askAgentToFix(programAttentionError.value)
    return
  }
  await askAgentForHelpUnblocking()
}

async function askAgentForHelpUnblocking() {
  chatPanelOpen.value = true
  if (!flow.value) return
  if (flowChatId.value == null) {
    await ensureFlowChat()
    if (flowChatId.value == null) return
  }
  fixingWithAgent.value = true
  try {
    const base = getApiBase()
    // The assistant reads analyze_flow for the real errors; this message
    // just points it at the failed runtime steps.
    const messageText = 'Some flow steps failed. Please take a look and fix the flow.'
    await axios.post(`${base}/chats/${flowChatId.value}/items`, {
      item_type: 'user_message',
      message_text: messageText,
    })
  } catch (err) {
    reportActionError("Couldn't send.", err)
  } finally {
    fixingWithAgent.value = false
  }
}

async function askAgentToFixStep(equation: { display_name?: string | null; equation_key: string }) {
  chatPanelOpen.value = true
  if (!flow.value) return
  if (flowChatId.value == null) {
    await ensureFlowChat()
    if (flowChatId.value == null) return
  }
  try {
    const base = getApiBase()
    // Step-level fix request. The assistant reads analyze_flow for the
    // actual error; the user message just points at which step failed.
    const label = equation.display_name || 'this step'
    const messageText = `The step "${label}" failed — please take a look and fix it.`
    await axios.post(`${base}/chats/${flowChatId.value}/items`, {
      item_type: 'user_message',
      message_text: messageText,
    })
  } catch (err) {
    reportActionError("Couldn't send.", err)
  }
}

// --- Keyboard navigation over pending tasks ---
const focusedTaskId = ref<string | null>(null)
const taskRefs = new Map<string, any>()

function registerTaskRef(taskId: string, el: any) {
  if (el == null) { taskRefs.delete(taskId); return }
  taskRefs.set(taskId, el)
}

function orderedPendingTaskIds(): string[] {
  return state.tasks.value.map(t => t.task_id)
}

function currentIndex(ids: string[]): number {
  if (!focusedTaskId.value) return -1
  return ids.indexOf(focusedTaskId.value)
}

function focusTask(id: string | null) {
  focusedTaskId.value = id
  if (!id) return
  const ref = taskRefs.get(id)
  const el: HTMLElement | undefined = ref?.el?.value || ref?.el || null
  if (el && typeof el.scrollIntoView === 'function') {
    el.scrollIntoView({ block: 'nearest' })
  }
  if (el && typeof el.focus === 'function') el.focus({ preventScroll: true })
}

function nextTask() {
  const ids = orderedPendingTaskIds()
  if (ids.length === 0) return
  const cur = currentIndex(ids)
  focusTask(ids[(cur + 1) % ids.length])
}
function prevTask() {
  const ids = orderedPendingTaskIds()
  if (ids.length === 0) return
  const cur = currentIndex(ids)
  focusTask(ids[(cur - 1 + ids.length) % ids.length])
}

function handleKey(e: KeyboardEvent) {
  // Leave keys another layer already handled, shortcuts, and open dialogs or
  // menus alone; those keys are not meant for the task list.
  if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || hasEscapeLayer()) return
  // Don't steal typing in inputs/textareas
  const target = e.target as HTMLElement | null
  if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)) {
    return
  }
  if (e.key === 'Tab') return

  if (!focusedTaskId.value && e.key === 'ArrowDown') { nextTask(); e.preventDefault(); return }
  if (!focusedTaskId.value && e.key === 'ArrowUp') { prevTask(); e.preventDefault(); return }

  if (focusedTaskId.value) {
    const ref = taskRefs.get(focusedTaskId.value)
    if (ref?.handleKey) {
      const handled = ref.handleKey(e)
      if (handled) {
        e.preventDefault()
        return
      }
    }
  }
  if (e.key === 'j' || e.key === 'ArrowDown') { nextTask(); e.preventDefault() }
  else if (e.key === 'k' || e.key === 'ArrowUp') { prevTask(); e.preventDefault() }
}

// The view stays cached in KeepAlive after navigating away; only listen
// while it is the visible screen.
onMounted(() => window.addEventListener('keydown', handleKey))
onActivated(() => window.addEventListener('keydown', handleKey))
onDeactivated(() => window.removeEventListener('keydown', handleKey))
onUnmounted(() => window.removeEventListener('keydown', handleKey))

// Auto-focus first pending task when the list changes
watch(() => state.tasks.value.map(t => t.task_id).join(','), (_new) => {
  const ids = orderedPendingTaskIds()
  if (focusedTaskId.value && !ids.includes(focusedTaskId.value)) {
    focusedTaskId.value = ids[0] || null
  } else if (!focusedTaskId.value && ids.length > 0) {
    focusedTaskId.value = ids[0]
  }
})

const renameOpen = ref(false)
async function renameFlow(name: string) {
  if (!flow.value) return
  try { await state.updateMetadata({ name }) } catch (err) { reportActionError("Couldn't update flow.", err) }
}
watch([() => route.query.rename, () => flow.value?.id], ([flag, id]) => {
  if (flag !== '1' || !id) return
  router.replace({ query: { ...route.query, rename: undefined } })
  if (isCompact.value) renameOpen.value = true
  else startEditName()
}, { immediate: true })
const moveProjectOpen = ref(false)
const moveEntityToProject = useEntityMove()
async function moveToProject(projectId: number | null) {
  if (!flow.value) return
  const updated = await moveEntityToProject('flow', flow.value.id, projectId)
  if (!updated) return
  flow.value = updated
  moveProjectOpen.value = false
}
function updateCompactHeader() {
  if (route.name !== 'flow' || String(route.params.id) !== String(flow.value?.id)) return
  setCompactTitle(flow.value?.name || 'Name this flow…', '', () => { renameOpen.value = true })
  setCompactMenu([
    ...(isPhone.value
      ? [
          ...backingTools.value.filter(t => t.has_changes).map(t => ({ label: `Update ${t.name}`, run: () => updateBackingTool(t) })),
          { label: backingTools.value.length === 0 ? 'Save custom tool' : 'Save as new tool', run: openFreezeDialog },
        ]
      : []),
    { label: 'Rename', run: () => { renameOpen.value = true } },
    { label: 'Move to project', run: () => { moveProjectOpen.value = true } },
    { label: 'Make a copy', run: doCopy },
    ...(hasInputFields.value ? [{ label: 'Reset inputs', run: resetInputsToDefaults }] : []),
    ...(isDev.value ? [{ label: 'Show code intro', run: handleShowCodeIntroModal }] : []),
    { label: 'Re-process flow', run: handleReparseFlow },
    { label: 'Clear flow', run: handleClearFlow, destructive: true },
    { label: 'Delete', run: handleDelete, destructive: true },
  ])
}
watch([() => flow.value?.id, () => flow.value?.name, isPhone, hasInputFields, isDev, () => backingTools.value.map(t => `${t.id}:${t.has_changes}`).join()], updateCompactHeader, { immediate: true })
onActivated(updateCompactHeader)
</script>
