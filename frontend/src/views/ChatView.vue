<template>
  <div class="flex flex-col h-full bg-base relative">
    <!-- Control Strip (top bar) - suppressed when embedded -->
    <Sheet :show="moveProjectOpen" title="Move to project" @close="moveProjectOpen = false">
      <ProjectPickerSubmenu v-if="moveProjectOpen" mode="move" :current-project-id="chat?.project_id" @select="moveToProject" />
    </Sheet>
    <RenameSheet :show="renameOpen" :name="chat?.name || ''" label="Rename chat" @close="renameOpen = false" @save="renameChatFromStrip" />
    <ChatDockHeader
      v-if="docked && chatId != null"
      :chat-id="chatId"
      :name="chat?.name || ''"
      :win="dockWin || 'row'"
      :presence="dockPresence"
      @rename="renameChatFromStrip"
    />
    <ChatControlStrip
      v-if="!narrow && !isCompact"
      :chat-name="chat?.name || ''"
      :mcp-driven="!!chat?.generation_settings?.mcp_origin"
      :chat-id="chatId"
      :view-mode="viewMode"
      :settings-panel-visible="settingsPanelVisible"
      :artifact-open="artifactStage.stageOpen.value"
      @toggle-artifact="artifactStage.toggle"
      @toggle-view="toggleView"
      @toggle-settings-panel="toggleSettingsPanel"
      @delete="confirmDelete"
      @fork="forkChat"
      @clone="cloneChat"
      @clear="clearChat"
      @copy-raw-messages="copyAllRawMessages"
      @rename="renameChatFromStrip"
      @open-small="openSmall"
      @copy-reference="copyChatReference"
    />

    <div v-if="agentPanel" class="flex shrink-0 items-center gap-2 border-b border-edge-subtle px-3 py-1.5">
      <ChatBubbleLeftRightIcon class="size-4 shrink-0 text-content-muted" />
      <span class="min-w-0 flex-1 truncate text-sm font-medium">{{ chat?.name || 'Agent' }}</span>
      <button type="button" class="grid size-8 place-items-center rounded-md text-content-secondary hover:bg-overlay-subtle coarse:size-11"
        aria-label="Open full chat" title="Open full chat" @click="expandToFull()">
        <ArrowsPointingOutIcon class="size-4" />
      </button>
      <button type="button" class="grid size-8 place-items-center rounded-md text-content-secondary hover:bg-overlay-subtle coarse:size-11"
        aria-label="Close agent panel" title="Close agent panel" @click="$emit('close-agent')">
        <XMarkIcon class="size-4" />
      </button>
    </div>
    <button v-else-if="agentParent && (!docked || dockWin === 'open')" type="button"
      class="flex min-h-9 items-center gap-2 self-start max-w-full px-page text-xs text-content-secondary hover:text-content coarse:min-h-11"
      @click="openAgent(agentParent.id)">
      <ArrowUturnLeftIcon class="size-4 shrink-0" />
      <span class="truncate">Parent · {{ agentParent.name }}</span>
    </button>
    <button v-if="!narrow && chat?.generation_settings?.editing_skill"
      class="mx-page flex w-fit max-w-full items-center gap-2 rounded-md px-2 py-1.5 text-ctl text-accent hover:bg-overlay-subtle"
      @click="router.push({ name: 'skills', query: { skill: chat.generation_settings.editing_skill } })">
      <BookOpenIcon class="size-4" />Back to skill
    </button>

    <!-- Content area: artifact stage (standalone only) + chat column.
         Docked as a row, the chat stays mounted (live status, attention, its
         queue) but shows only the dock header. -->
    <div v-show="!docked || dockWin === 'open'" class="flex flex-1 min-h-0 relative overflow-hidden chat-split">
    <div
      class="flex flex-1 flex-col min-h-0 min-w-0 transition-[flex-grow] duration-[180ms] ease-out"
      :class="artifactStage.resizing.value ? '!transition-none' : ''"
      :style="(!narrow || (embedded && artifactStage.workspaceFile.value)) && !isCompact
        ? { flex: `${stageSqueezesChat ? '0 1' : '1 1'} ${artifactStage.width.value}px`, minWidth: `${CHAT_MIN_WIDTH}px` }
        : {}"
    >
      <!-- Chat + Settings horizontal row -->
      <div class="flex flex-1 min-h-0 relative">
        <!-- Main chat area -->
        <div class="flex-1 flex flex-col min-w-0">
    <!-- Chat Messages Area -->
    <div class="flex-1 min-h-0 overflow-y-auto px-page pt-4 pb-2 space-y-4 custom-scrollbar compact:pt-3 compact:pb-1" ref="messagesContainer" data-chat-scroller @scroll.passive="onTranscriptScroll" @click.capture="onTranscriptClick">
      <!-- Connection Error -->
      <ConnectionError
        v-if="loadError"
        @retry="reloadAll"
      />

      <div v-else-if="loading" class="text-content-tertiary text-center">
        Loading chat...
      </div>

      <template v-else>
        <div v-if="items.length === 0 && !hasMore && pendingMessages.length === 0" class="text-content-tertiary text-center mt-8">
          Start a conversation...
        </div>

      <!-- Also shown when only older history remains (e.g. every recent item
           was deleted), so the load-more sentinel can still reach it. -->
      <div v-if="items.length > 0 || hasMore || pendingMessages.length > 0" ref="transcriptColumn" class="mx-auto w-full" :class="chatColumnClass">
        <!-- Load more trigger (scroll-based) -->
        <div v-if="hasMore" ref="loadMoreSentinel" class="text-center mb-4 py-2">
          <span class="text-content-tertiary text-sm">Loading older messages...</span>
        </div>

        <!-- Raw JSON View -->
        <div v-if="viewMode === 'raw'" class="space-y-2">
          <!-- System Prompt Bubble (collapsible) -->
          <div v-if="debugSystemPrompt" class="bg-base border border-blue-500/30 rounded overflow-hidden">
            <div class="flex items-center justify-between px-3 py-2">
              <button
                @click="systemPromptExpanded = !systemPromptExpanded"
                class="flex-1 flex items-center justify-between text-left hover:bg-surface -mx-3 -my-2 px-3 py-2 transition-colors"
              >
                <div class="flex items-center gap-2">
                  <span class="text-xs font-medium text-blue-500">System Prompt</span>
                  <span
                    v-if="debugAgentVersion"
                    class="text-[10px] px-1.5 py-0.5 rounded border bg-blue-500/15 border-blue-500/50 text-blue-400"
                  >
                    {{ debugAgentVersion.toUpperCase() }}
                  </span>
                </div>
                <div class="flex items-center gap-2 text-content-muted text-[10px]">
                  <span>{{ debugSystemPrompt.length.toLocaleString() }} chars</span>
                  <ChevronDownIcon v-if="!systemPromptExpanded" class="w-4 h-4" />
                  <ChevronUpIcon v-else class="w-4 h-4" />
                </div>
              </button>
              <button
                @click.stop="copySystemPrompt"
                class="ml-2 p-1 rounded hover:bg-surface-raised text-content-muted hover:text-content-secondary transition-colors"
                title="Copy system prompt to clipboard"
              >
                <ClipboardDocumentListIcon class="w-4 h-4" />
              </button>
            </div>
            <div v-if="systemPromptExpanded" class="border-t border-edge p-3 max-h-[60vh] overflow-y-auto">
              <pre class="text-[11px] text-content-secondary whitespace-pre-wrap font-mono select-text">{{ debugSystemPrompt }}</pre>
            </div>
          </div>
          <div v-else-if="debugLoading" class="bg-base border border-edge rounded px-3 py-2">
            <span class="text-xs text-content-muted">Loading system prompt...</span>
          </div>

          <!-- Chat Items -->
          <div
            v-for="item in topLevelItems"
            :key="item.id"
            :data-item-id="item.id"
            class="bg-base border border-edge rounded p-3 relative transition-all"
            :class="{ 'border-purple-500': focusedItemId === item.id }"
          >
            <div class="absolute top-2 right-2 flex gap-1">
              <!-- View LLM Trace (for items with associated traces) -->
              <button
                v-if="hasTraceForItem(item)"
                @click="openTraceForItem(item)"
                class="p-1 rounded debug-btn debug-btn-purple"
                title="View LLM trace"
              >
                <ChartBarSquareIcon class="w-4 h-4" />
              </button>
              <!-- Replay (user messages only) -->
              <button
                v-if="item.item_type === 'user_message' && !isStopEvent(item) && !backgroundNotice(item) && !timerNotice(item) && !agentNotice(item) && !agentFrom(item)"
                @click="replayFromHere(item)"
                class="p-1 rounded debug-btn debug-btn-emerald"
                title="Delete from here and resend this message"
              >
                <!-- Custom replay icon: play with circular arrow -->
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-4 h-4">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M4.5 12a7.5 7.5 0 0 1 12.803-5.303" />
                  <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 12a7.5 7.5 0 0 1-12.803 5.303" />
                  <path stroke-linecap="round" stroke-linejoin="round" d="M16.5 4.5l.803 2.197L19.5 7.5" />
                  <path stroke-linecap="round" stroke-linejoin="round" d="M10 8.5v7l5.5-3.5-5.5-3.5z" />
                </svg>
              </button>
              <!-- Copy JSON from here -->
              <button
                @click="copyJsonFromHere(item.id)"
                class="p-1 rounded debug-btn debug-btn-amber flex items-center gap-0.5"
                title="Copy JSON from here to clipboard"
              >
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3 h-3">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M15.666 3.888A2.25 2.25 0 0 0 13.5 2.25h-3c-1.03 0-1.9.693-2.166 1.638m7.332 0c.055.194.084.4.084.612v0a.75.75 0 0 1-.75.75H9a.75.75 0 0 1-.75-.75v0c0-.212.03-.418.084-.612m7.332 0c.646.049 1.288.11 1.927.184 1.1.128 1.907 1.077 1.907 2.185V19.5a2.25 2.25 0 0 1-2.25 2.25H6.75A2.25 2.25 0 0 1 4.5 19.5V6.257c0-1.108.806-2.057 1.907-2.185a48.208 48.208 0 0 1 1.927-.184" />
                </svg>
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3 h-3">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 5.25 7.5 7.5 7.5-7.5m-15 6 7.5 7.5 7.5-7.5" />
                </svg>
              </button>
              <!-- Delete from here -->
              <button
                @click="deleteFromHere(item.id)"
                class="p-1 rounded debug-btn debug-btn-red flex items-center gap-0.5"
                title="Delete this and all below"
              >
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3 h-3">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
                </svg>
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3 h-3">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 5.25 7.5 7.5 7.5-7.5m-15 6 7.5 7.5 7.5-7.5" />
                </svg>
              </button>
              <!-- Delete single -->
              <button
                @click="deleteItem(item.id)"
                class="p-1 rounded debug-btn debug-btn-red"
                title="Delete item"
              >
                <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-4 h-4">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
                </svg>
              </button>
            </div>
            <div class="text-xs text-content-muted mb-1">
              ID: {{ item.id }} | Type: {{ item.item_type }} | Created: {{ new Date(item.created_at).toLocaleString() }}
            </div>
            <pre class="text-xs text-content-secondary overflow-x-auto whitespace-pre-wrap json-highlighted select-text" v-html="formatJsonWithHighlighting(item)"></pre>
            <!-- Subagent child items (delegate deep-dive in raw view) -->
            <details v-if="item.item_type === 'tool_call' && item.tool_name === 'delegate' && getChildItems(item.id).length > 0" class="mt-2 border-t border-edge pt-2">
              <summary class="text-xs text-purple-400 cursor-pointer hover:text-purple-300 flex items-center gap-2">
                <span>Subagent activity ({{ getChildItems(item.id).length }} items)</span>
                <button
                  @click.stop.prevent="copyChildItems(item.id)"
                  class="p-0.5 rounded hover:bg-purple-500/20 text-purple-400 hover:text-purple-300"
                  title="Copy subagent trace to clipboard"
                >
                  <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-3.5 h-3.5">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M15.666 3.888A2.25 2.25 0 0 0 13.5 2.25h-3c-1.03 0-1.9.693-2.166 1.638m7.332 0c.055.194.084.4.084.612v0a.75.75 0 0 1-.75.75H9a.75.75 0 0 1-.75-.75v0c0-.212.03-.418.084-.612m7.332 0c.646.049 1.288.11 1.927.184 1.1.128 1.907 1.077 1.907 2.185V19.5a2.25 2.25 0 0 1-2.25 2.25H6.75A2.25 2.25 0 0 1 4.5 19.5V6.257c0-1.108.806-2.057 1.907-2.185a48.208 48.208 0 0 1 1.927-.184" />
                  </svg>
                </button>
              </summary>
              <div class="mt-2 ml-4 space-y-2 border-l-2 border-purple-500/30 pl-3">
                <div
                  v-for="child in getChildItems(item.id)"
                  :key="child.id"
                  class="bg-surface border border-edge rounded p-2"
                >
                  <div class="text-xs text-content-muted mb-1">
                    ID: {{ child.id }} | Type: {{ child.item_type }} | Created: {{ new Date(child.created_at).toLocaleString() }}
                  </div>
                  <pre class="text-xs text-content-secondary overflow-x-auto whitespace-pre-wrap json-highlighted select-text" v-html="formatJsonWithHighlighting(child)"></pre>
                </div>
              </div>
            </details>
          </div>

          <!-- Conversation Summary -->
          <div v-if="debugMessages" class="bg-surface border border-edge rounded px-3 py-2 mt-4 space-y-1.5">
            <div class="flex items-center justify-between">
              <span class="text-xs text-content-tertiary">{{ getContextSummary() }}</span>
              <button @click="fetchDebugMessages" class="text-[10px] text-content-muted hover:text-content-secondary">refresh</button>
            </div>
            <!-- Token usage from last LLM call -->
            <div v-if="llmUsage?.context_tokens" class="flex items-center gap-3">
              <div class="flex-1 h-1.5 bg-surface-raised rounded-full overflow-hidden">
                <div
                  class="h-full rounded-full transition-all duration-300"
                  :class="tokenUsagePercent > 80 ? 'bg-red-500' : tokenUsagePercent > 50 ? 'bg-amber-500' : 'bg-emerald-500'"
                  :style="{ width: tokenUsagePercent + '%' }"
                />
              </div>
              <span class="text-[10px] text-content-muted whitespace-nowrap">
                {{ formatTokenCount(llmUsage.context_tokens) }} / {{ formatTokenCount(contextLimit) }} tokens
                <span v-if="llmUsage.completion_tokens">(+{{ formatTokenCount(llmUsage.completion_tokens) }} out)</span>
              </span>
            </div>
          </div>
        </div>

        <!-- Normal Chat View -->
        <div v-else class="space-y-2">
          <!-- The window began inside a subagent run whose delegate call is
               older than it: show the run until paging brings the call in. -->
          <div v-if="hasMore && orphanSubagentSteps" class="flex justify-start" data-partial-turn>
            <div class="activity-group">
              <div class="activity-summary" style="cursor: default;">
                <span class="activity-tool-list"><span class="activity-tool-name">Subagent activity</span></span>
                <span class="text-content-tertiary">{{ orphanSubagentSteps }} {{ orphanSubagentSteps === 1 ? 'step' : 'steps' }} · earlier steps not loaded</span>
              </div>
            </div>
          </div>
          <div
            v-for="item in topLevelItems"
            :key="item.id"
            :data-scroll-anchor="`item:${item.id}`"
            class="chat-item [content-visibility:auto] [contain-intrinsic-size:auto_80px] empty:[content-visibility:visible] empty:[contain-intrinsic-size:none] print:[content-visibility:visible] print:[contain-intrinsic-size:none]"
          >
          <!-- Activity Group: skip non-first items (they render as part of the group) -->
          <template v-if="getActivityGroup(item.id) && !isFirstInActivityGroup(item.id)"></template>

          <!-- Activity Group: render collapsed/expanded group at first item position -->
          <!-- Activity Group: hide if all tools are infrastructure and not running -->
          <template v-else-if="isFirstInActivityGroup(item.id) && !getActivityGroupSummary(getActivityGroup(item.id)).isRunning && getActivityGroupSummary(getActivityGroup(item.id)).toolNames.length === 0"></template>

          <div v-else-if="isFirstInActivityGroup(item.id)" class="flex justify-start">
            <div class="activity-group" :class="[getActivityGroupSummary(getActivityGroup(item.id)).isRunning && activityLive ? 'activity-group--running' : '[&_.activity-tool-name]:text-content-tertiary']">
              <!-- Collapsed summary line -->
              <div
                class="activity-summary"
                @click="toggleActivityGroup(getActivityGroup(item.id).id)"
              >
                <ChevronRightIcon
                  class="activity-chevron"
                  :class="{ 'rotate-90': isActivityGroupExpanded(getActivityGroup(item.id).id) }"
                />
                <template v-if="getActivityGroupSummary(getActivityGroup(item.id)).isRunning && activityLive">
                  <span class="activity-pulse"></span>
                </template>
                <span class="activity-tool-list">
                  <template v-if="getActivityGroupSummary(getActivityGroup(item.id)).toolNames.length > 0">
                    <span class="activity-tool-name">{{ getActivityGroupSummary(getActivityGroup(item.id)).toolNames[getActivityGroupSummary(getActivityGroup(item.id)).toolNames.length - 1] }}</span>
                  </template>
                  <span v-else-if="!getActivityGroupSummary(getActivityGroup(item.id)).hasRunningThinking" class="activity-tool-name">Working</span>
                </span>
                <span v-if="getActivityGroupSummary(getActivityGroup(item.id)).hasRunningThinking" class="activity-thinking" :class="{ 'activity-thinking--solo': getActivityGroupSummary(getActivityGroup(item.id)).toolNames.length === 0 }">
                    <span class="thinking-dots">thinking</span>
                </span>
                <span v-if="getActivityGroupSummary(getActivityGroup(item.id)).hasFailed && !getActivityGroupSummary(getActivityGroup(item.id)).isRunning && isLastActivityGroup(getActivityGroup(item.id))" :class="ACTIVITY_FAILED_BADGE_CLASS">failed</span>
                <span v-if="getActivityGroup(item.id).id === partialActivityGroupId" class="text-content-tertiary" data-partial-group>earlier steps not loaded</span>
              </div>

              <button v-for="folder in writtenSkills(getActivityGroup(item.id))" :key="folder"
                class="my-1 flex items-center gap-2 rounded-md bg-surface-raised px-3 py-2 text-ctl text-content hover:bg-surface-hover"
                @click="router.push({ name: 'skills', query: { folder } })">
                <BookOpenIcon class="h-icon-nav w-icon-nav text-accent" />Open skill · {{ skillName(folder) }}
              </button>

              <button v-for="target in launchedChats(getActivityGroup(item.id))" :key="target.chat_id" type="button"
                class="my-1 flex max-w-full items-center gap-2 rounded-md bg-surface-raised px-3 py-2 text-ctl text-content hover:bg-surface-hover"
                @click="openAgent(target.chat_id)">
                <ChatBubbleLeftRightIcon class="size-4 shrink-0 text-accent" />
                <span class="truncate">Open chat · {{ target.name || target.chat_id }}</span>
              </button>

              <!-- Expanded timeline -->
              <div v-if="isActivityGroupExpanded(getActivityGroup(item.id).id)" class="activity-timeline">
                <div
                  v-for="(actItem, stepIdx) in getVisibleActivityItems(getActivityGroup(item.id))"
                  :key="actItem.id"
                  :data-scroll-anchor="`step:${actItem.id}`"
                  class="activity-step"
                  :class="{ 'activity-step--last': stepIdx === getVisibleActivityItems(getActivityGroup(item.id)).length - 1 }"
                >
                  <div class="activity-step-connector">
                    <div class="activity-step-branch"></div>
                  </div>
                  <!-- Thinking step (expandable when content available) -->
                  <template v-if="actItem.item_type === 'assistant_message' && hasThinking(actItem)">
                    <div v-if="isThinkingInterrupted(actItem)" class="activity-step-summary" style="cursor: default;">
                      <span class="text-content-muted">Interrupted</span>
                    </div>
                    <details v-else-if="getThinkingContent(actItem)" class="activity-details flex-1 min-w-0">
                      <summary class="activity-step-summary">
                        <template v-if="isThinkingInProgress(actItem)">
                          <span class="thinking-dots text-content-muted">Thinking</span>
                        </template>
                        <template v-else>
                          <span class="text-content-muted">Thought for {{ getThinkingDuration(actItem) }}</span>
                        </template>
                      </summary>
                      <div class="activity-step-content">
                        <ChatMarkdown class="prose prose-sm max-w-none text-content-secondary select-text" :html="renderMarkdown(getThinkingContent(actItem))" />
                      </div>
                    </details>
                    <div v-else-if="isThinkingInProgress(actItem)" class="activity-step-summary" style="cursor: default;">
                      <span class="thinking-dots text-content-muted">Thinking</span>
                    </div>
                  </template>

                  <!-- Tool call step: browse_web gets a flat row with clickable link -->
                  <template v-else-if="actItem.item_type === 'tool_call' && actItem.tool_name === 'browse_web'">
                    <div class="activity-step-summary" style="cursor: default;">
                      <span class="activity-step-name">{{ getToolCallDisplayName(actItem) }}</span>
                      <a
                        v-if="devModeRef && actItem.tool_args?.action === 'fetch' && actItem.tool_args?.url"
                        :href="actItem.tool_args.url"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="activity-step-preview hover:underline cursor-pointer"
                      >{{ actItem.tool_args.url }}</a>
                      <span v-else-if="devModeRef && getToolCallPreview(actItem)" class="activity-step-preview">{{ getToolCallPreview(actItem) }}</span>
                      <span v-if="getToolCallStatus(actItem) === 'failed'" :class="ACTIVITY_FAILED_BADGE_CLASS">failed</span>
                      <span v-if="getToolCallStatus(actItem) === 'running'" :class="ACTIVITY_RUNNING_BADGE_CLASS">running</span>
                    </div>

                  <!-- Tool call step: delegate gets nested subagent activity -->
                  </template>
                  <template v-else-if="actItem.item_type === 'tool_call' && actItem.tool_name === 'delegate'">
                    <details class="activity-details flex-1 min-w-0" :open="isDelegateExpanded(actItem.id) || undefined" @toggle="onDelegateToggle(actItem.id, $event)">
                      <summary class="activity-step-summary">
                        <span class="activity-step-name">{{ getToolCallDisplayName(actItem) }}</span>
                        <span v-if="getDelegateActivitySummary(actItem.id).hasRunningThinking" class="activity-thinking">
                          <span class="thinking-dots">thinking</span>
                        </span>
                        <span
                          v-if="getToolCallStatus(actItem) === 'failed'"
                          :class="ACTIVITY_FAILED_BADGE_CLASS"
                        >failed</span>
                        <span
                          v-if="getToolCallStatus(actItem) === 'running' && !getDelegateActivitySummary(actItem.id).isRunning"
                          :class="ACTIVITY_RUNNING_BADGE_CLASS"
                        >running</span>
                        <span
                          v-if="getDelegateActivitySummary(actItem.id).isRunning"
                          :class="ACTIVITY_RUNNING_BADGE_CLASS"
                        >running</span>
                      </summary>
                      <!-- Nested subagent activity — continues the tree structure -->
                      <div v-if="getDelegateActivityItems(actItem.id).length > 0" class="activity-timeline">
                        <div
                          v-for="(childItem, childIdx) in getDelegateActivityItems(actItem.id)"
                          :key="childItem.id"
                          :data-scroll-anchor="`step:${childItem.id}`"
                          class="activity-step"
                          :class="{ 'activity-step--last': childIdx === getDelegateActivityItems(actItem.id).length - 1 }"
                        >
                          <div class="activity-step-connector">
                            <div class="activity-step-branch"></div>
                          </div>
                          <!-- Thinking step -->
                          <template v-if="childItem.item_type === 'assistant_message' && hasThinking(childItem)">
                            <div v-if="isThinkingInterrupted(childItem)" class="activity-step-summary" style="cursor: default;">
                              <span class="text-content-muted">Interrupted</span>
                            </div>
                            <details v-else-if="getThinkingContent(childItem)" class="activity-details flex-1 min-w-0">
                              <summary class="activity-step-summary">
                                <template v-if="isThinkingInProgress(childItem)">
                                  <span class="thinking-dots text-content-muted">Thinking</span>
                                </template>
                                <template v-else>
                                  <span class="text-content-muted">Thought for {{ getThinkingDuration(childItem) }}</span>
                                </template>
                              </summary>
                              <div class="activity-step-content">
                                <ChatMarkdown class="prose prose-sm max-w-none text-content-secondary select-text" :html="renderMarkdown(getThinkingContent(childItem))" />
                              </div>
                            </details>
                            <div v-else-if="isThinkingInProgress(childItem)" class="activity-step-summary" style="cursor: default;">
                              <span class="thinking-dots text-content-muted">Thinking</span>
                            </div>
                          </template>
                          <!-- Tool call step — expandable like parent tool calls -->
                          <template v-else-if="childItem.item_type === 'tool_call'">
                            <details class="activity-details flex-1 min-w-0">
                              <summary class="activity-step-summary">
                                <span class="activity-step-name">{{ getToolCallDisplayName(childItem) }}</span>
                                <span v-if="devModeRef && getToolCallPreview(childItem)" class="activity-step-preview">{{ getToolCallPreview(childItem) }}</span>
                                <span v-if="getDelegateChildToolStatus(childItem) === 'failed'" :class="ACTIVITY_FAILED_BADGE_CLASS">failed</span>
                                <span v-if="getDelegateChildToolStatus(childItem) === 'running'" :class="ACTIVITY_RUNNING_BADGE_CLASS">running</span>
                              </summary>
                              <div v-if="getDelegateChildToolDetails(childItem) || getDelegateChildToolStatus(childItem) === 'failed' || (devModeRef && getToolCallResultData(childItem))" class="activity-step-content">
                                <div v-if="getDelegateChildToolStatus(childItem) === 'failed'" class="text-sm text-red-400/80 mb-1">
                                  {{ getDelegateChildToolError(childItem) }}
                                </div>
                                <template v-if="getDelegateChildToolDetails(childItem)">
                                  <div v-if="getToolCallDetailKind(childItem) === 'code'" class="activity-code-block">
                                    <pre class="text-sm leading-6 select-text"><code v-html="renderHighlightedCode(getDelegateChildToolDetails(childItem), getToolCallLanguage(childItem))" /></pre>
                                  </div>
                                  <div v-else-if="getToolCallDetailKind(childItem) === 'json' && devModeRef" class="activity-code-block">
                                    <pre class="text-xs text-content-secondary whitespace-pre-wrap json-highlighted select-text" v-html="formatToolCallJson(childItem)"></pre>
                                  </div>
                                   <div v-else-if="getToolCallDetailKind(childItem) !== 'json'" class="text-sm text-content-secondary whitespace-pre-wrap break-words select-text">{{ getDelegateChildToolDetails(childItem) }}</div>
                                </template>
                                <div v-if="devModeRef && getToolCallResultData(childItem)" class="activity-code-block mt-1">
                                  <div class="text-xs font-semibold text-content-secondary mb-0.5">Response</div>
                                  <pre class="text-xs text-content-secondary whitespace-pre-wrap json-highlighted select-text" v-html="formatToolResultJson(childItem)"></pre>
                                </div>
                              </div>
                            </details>
                          </template>
                        </div>
                      </div>
                    </details>
                  </template>

                  <!-- Tool call step: expandable only when there is visible content -->
                  <template v-else-if="actItem.item_type === 'tool_call'">
                    <details v-if="toolCallHasExpandableContent(actItem)" class="activity-details flex-1 min-w-0">
                      <summary class="activity-step-summary">
                        <span class="activity-step-name">{{ getToolCallDisplayName(actItem) }}</span>
                        <span v-if="devModeRef && getToolCallPreview(actItem)" class="activity-step-preview">{{ getToolCallPreview(actItem) }}</span>
                        <span
                          v-if="getToolCallStatus(actItem) === 'failed'"
                          :class="ACTIVITY_FAILED_BADGE_CLASS"
                        >failed</span>
                        <span
                          v-if="getToolCallStatus(actItem) === 'running'"
                          :class="ACTIVITY_RUNNING_BADGE_CLASS"
                        >running</span>
                      </summary>
                      <div v-if="getToolCallDetails(actItem) || getToolCallStatus(actItem) === 'failed' || (devModeRef && getToolCallResultData(actItem))" class="activity-step-content">
                        <div v-if="getToolCallStatus(actItem) === 'failed'" class="text-sm text-red-400/80 mb-1">
                          {{ getToolCallErrorMessage(actItem) }}
                        </div>
                        <template v-if="getToolCallDetails(actItem)">
                          <div v-if="getToolCallDetailKind(actItem) === 'code'" class="activity-code-block">
                            <pre class="text-sm leading-6 select-text"><code v-html="renderHighlightedCode(getToolCallDetails(actItem), getToolCallLanguage(actItem))" /></pre>
                          </div>
                          <div v-else-if="getToolCallDetailKind(actItem) === 'json' && devModeRef" class="activity-code-block">
                            <pre class="text-xs text-content-secondary whitespace-pre-wrap json-highlighted select-text" v-html="formatToolCallJson(actItem)"></pre>
                          </div>
                           <div v-else-if="getToolCallDetailKind(actItem) !== 'json'" class="text-sm text-content-secondary whitespace-pre-wrap break-words select-text">{{ getToolCallDetails(actItem) }}</div>
                        </template>
                        <div v-if="devModeRef && getToolCallResultData(actItem)" class="activity-code-block mt-1">
                          <div class="text-xs font-semibold text-content-secondary mb-0.5">Response</div>
                          <pre class="text-xs text-content-secondary whitespace-pre-wrap json-highlighted select-text" v-html="formatToolResultJson(actItem)"></pre>
                        </div>
                      </div>
                    </details>
                    <div v-else class="activity-step-summary activity-details flex-1 min-w-0" style="cursor: default; list-style: none;">
                      <span class="activity-step-name">{{ getToolCallDisplayName(actItem) }}</span>
                      <span v-if="devModeRef && getToolCallPreview(actItem)" class="activity-step-preview">{{ getToolCallPreview(actItem) }}</span>
                      <span
                        v-if="getToolCallStatus(actItem) === 'running'"
                        :class="ACTIVITY_RUNNING_BADGE_CLASS"
                      >running</span>
                    </div>
                  </template>
                </div>
              </div>
            </div>
          </div>

          <!-- User Message: right-aligned, max 50% width (expands when editing) -->
          <!-- Stop event: subtle centered "Interrupted" indicator -->
          <div v-else-if="item.item_type === 'user_message' && isStopEvent(item)" class="flex justify-center py-1">
            <span class="text-xs text-content-muted italic">Interrupted</span>
          </div>

          <!-- A background task's receipt, addressed to the agent -->
          <div v-else-if="item.item_type === 'user_message' && timerNotice(item)" class="flex justify-center py-1">
            <span class="text-xs text-content-muted" :title="getItemMetadata(item)?.timer?.note">{{ timerNotice(item) }}</span>
          </div>

          <div v-else-if="item.item_type === 'user_message' && backgroundNotice(item)" class="flex justify-center py-1">
            <span class="text-xs text-content-muted">{{ backgroundNotice(item) }}</span>
          </div>

          <div v-else-if="item.item_type === 'user_message' && agentNotice(item)" class="flex justify-center">
            <button type="button" class="flex min-h-8 min-w-0 items-center gap-1.5 rounded-md px-2 text-xs text-content-muted hover:bg-overlay-subtle hover:text-content coarse:min-h-11"
              data-agent-notice @click="openAgent(agentNotice(item).chat_id)">
              <ChatBubbleLeftRightIcon class="size-3.5 shrink-0" />
              <span class="truncate">{{ agentNotice(item).name }}</span>
              <span class="shrink-0">· {{ agentNoticeText(agentNotice(item)) }}</span>
              <ChevronRightIcon class="size-3.5 shrink-0" />
            </button>
          </div>

          <div v-else-if="item.item_type === 'user_message'" class="flex justify-end">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="right"
              :class="editingItemId === item.id || agentFrom(item) ? 'max-w-[80%]' : getSheetReview(item) ? 'w-full max-w-[440px]' : 'max-w-[50%]'"
              :show-actions="editingItemId !== item.id"
              :show-edit="!!item.message_text && !agentFrom(item)"
              :show-replay="!!item.message_text && !agentFrom(item)"
              @edit="startEditing(item)"
              @replay="replayFromHere(item)"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="bg-surface-raised text-content rounded-lg px-4 py-2.5 compact:text-read">
                <button v-if="agentFrom(item)" type="button"
                  class="mb-1 flex max-w-full items-center gap-1 truncate text-xs text-content-muted hover:text-content"
                  @click="openAgent(agentFrom(item))">
                  <ChatBubbleLeftRightIcon class="size-3.5 shrink-0" />
                  <span class="truncate">From {{ agentParent?.id === agentFrom(item) ? agentParent.name : 'chat ' + agentFrom(item) }}</span>
                </button>
                <!-- Attachments -->
                <div v-if="getMessageAttachments(item).length > 0" class="flex flex-wrap gap-2 mb-2">
                  <AudioOr
                    v-for="(attachment, idx) in getMessageAttachments(item)"
                    :key="idx"
                    :media-id="attachment.deleted ? null : attachment.media_id"
                    @open="openMediaDetails(attachment.media_id)"
                    class="w-80"
                  >
                    <div class="w-16 h-16 rounded overflow-hidden flex-shrink-0">
                      <!-- Deleted asset placeholder (deleted flag from API or broken during session) -->
                      <div
                        v-if="attachment.deleted || (attachment.media_id && isMediaBroken(attachment.media_id))"
                        class="w-full h-full bg-surface flex items-center justify-center"
                        title="Asset deleted"
                      >
                        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="w-6 h-6 text-content-muted">
                          <path fill-rule="evenodd" d="M8.75 1A2.75 2.75 0 006 3.75v.443c-.795.077-1.584.176-2.365.298a.75.75 0 10.23 1.482l.149-.022.841 10.518A2.75 2.75 0 007.596 19h4.807a2.75 2.75 0 002.742-2.53l.841-10.52.149.023a.75.75 0 00.23-1.482A41.03 41.03 0 0014 4.193V3.75A2.75 2.75 0 0011.25 1h-2.5zM10 4c.84 0 1.673.025 2.5.075V3.75c0-.69-.56-1.25-1.25-1.25h-2.5c-.69 0-1.25.56-1.25 1.25v.325C8.327 4.025 9.16 4 10 4zM8.58 7.72a.75.75 0 00-1.5.06l.3 7.5a.75.75 0 101.5-.06l-.3-7.5zm4.34.06a.75.75 0 10-1.5-.06l-.3 7.5a.75.75 0 101.5.06l.3-7.5z" clip-rule="evenodd" />
                        </svg>
                      </div>
                      <!-- Library media (has media_id) — click opens generation/image details -->
                      <span v-else-if="attachment.workspace_ref" class="text-xs font-mono p-2 break-all">{{ attachment.filename }}</span>
                      <ElementAttachmentTile v-else-if="attachment.element" :attachment="attachment" />
                      <MediaImage
                        v-else-if="attachment.media_id"
                        :mediaId="attachment.media_id"
                        :thumbnail="true"
                        :thumbnailSize="128"
                        containerClass="w-full h-full cursor-pointer"
                        @click="openMediaDetails(attachment.media_id)"
                        @error="handleMediaLoadError(attachment.media_id)"
                      />
                      <!-- Reference file (path only) -->
                      <AppImage
                        v-else
                        :src="getAttachmentThumbnail(attachment)"
                        containerClass="w-full h-full"
                      />
                    </div>
                  </AudioOr>
                </div>
                <!-- Flow reference chips (parsed from the message header so
                     the raw markdown transport never shows up in the bubble) -->
                <div
                  v-if="getMessageRefs(item).length > 0"
                  class="flex flex-wrap gap-1 mb-2"
                >
                  <FlowRefChip
                    v-for="r in getMessageRefs(item)"
                    :key="r.refKey"
                    :label="r.label"
                    :breadcrumb="r.breadcrumb"
                    variant="bubble"
                  />
                </div>
                <!-- A contact sheet review the user sent: what the agent reads, as a card -->
                <SheetReviewMessage v-if="getSheetReview(item) && editingItemId !== item.id" :review="getSheetReview(item)" @open="openSheetFromChat({ artifact: { asset_id: getSheetReview(item).asset_id } })" />
                <!-- Message text (or inline editor) -->
                <div v-else-if="getMessageBodyText(item)">
                  <!-- Inline editor when editing this item -->
                  <textarea v-no-autocorrect
                    v-if="editingItemId === item.id"
                    data-edit-input
                    ref="editTextarea"
                    v-model="editingText"
                    @keydown="handleEditKeydown($event, item)"
                    @blur="cancelEditing"
                    @input="autoResizeEditTextarea"
                    :style="{ minWidth: editingMinSize.width + 'px', minHeight: editingMinSize.height + 'px' }"
                    class="w-full bg-overlay-subtle text-content rounded-md px-3 py-2 resize-none focus:outline-none focus-visible:ring-2 ring-accent/60"
                  ></textarea>
                  <!-- Normal text display -->
                  <span v-else class="whitespace-pre-wrap break-words select-text">{{ getMessageBodyText(item) }}</span>
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Assistant Message: left-aligned, can expand -->
          <div v-else-if="item.item_type === 'assistant_message' && (hasThinking(item) || getDisplayText(item))" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="getReplyTime(item)"
              align="left"
              :show-thumbs="true"
              :thumb-agent-context="chat?.flow_id ? 'flow' : 'main'"
              :thumb-package-source="{ type: 'chat', chatId }"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="space-y-1.5">
                <!-- Thinking indicator (hidden when absorbed by preceding activity group) -->
                <template v-if="hasThinking(item) && !itemsFollowingActivityGroup.has(item.id)">
                  <div v-if="isThinkingInterrupted(item)" class="activity-summary select-none" style="display: inline-flex; cursor: default;">
                    <span class="text-content-muted">Interrupted</span>
                  </div>
                  <details v-else-if="getThinkingContent(item)" class="activity-details inline-block">
                    <summary class="activity-summary" style="display: inline-flex;">
                      <ChevronRightIcon class="activity-chevron" />
                      <template v-if="isThinkingInProgress(item)">
                        <span class="activity-pulse"></span>
                        <span class="thinking-dots">thinking</span>
                      </template>
                      <template v-else>
                        <span>Thought for {{ getThinkingDuration(item) }}</span>
                      </template>
                    </summary>
                    <div class="activity-step-content mt-1.5">
                      <ChatMarkdown class="prose prose-sm max-w-none text-content-secondary select-text" :html="renderMarkdown(getThinkingContent(item))" />
                    </div>
                  </details>
                  <div v-else-if="isThinkingInProgress(item)" class="activity-summary select-none" style="display: inline-flex; cursor: default;">
                    <span class="activity-pulse"></span>
                    <span class="thinking-dots">thinking</span>
                  </div>
                </template>
                <div
                  v-if="getDisplayText(item)"
                  class="text-content py-2.5 prose prose-sm compact:prose-read max-w-none select-text"
                >
                  <template v-for="(seg, segIdx) in parseMarkdownSegments(getDisplayText(item))" :key="segIdx">
                    <ChatMarkdown v-if="seg.type === 'html'" :html="seg.content" />
                    <AudioOr v-else-if="seg.type === 'media'" :media-id="seg.mediaId" class="not-prose my-2 w-[480px]" @open="openSlideshow(seg.mediaId, item.id, `message:${seg.mediaIndex}`)">
                      <MediaImage
                        :media-id="seg.mediaId"
                        :thumbnail="true"
                        :thumbnail-size="512"
                        container-class="w-[320px] h-[200px] rounded-lg overflow-hidden cursor-pointer my-2"
                        img-class="w-full h-full object-cover"
                        @click="openSlideshow(seg.mediaId, item.id, `message:${seg.mediaIndex}`)"
                      />
                    </AudioOr>
                  </template>
                </div>
                <!-- Dev mode: per-item token usage -->
                <div v-if="devModeRef && item.item_metadata?.llm_usage" class="text-[10px] text-content-muted font-mono px-1 select-none">
                  {{ item.item_metadata.llm_usage.model }} · {{ formatTokenCount(item.item_metadata.llm_usage.prompt_tokens) }} in / {{ formatTokenCount(item.item_metadata.llm_usage.completion_tokens) }} out<template v-if="item.item_metadata.llm_usage.reasoning_tokens"> / {{ formatTokenCount(item.item_metadata.llm_usage.reasoning_tokens) }} reasoning</template><template v-if="item.item_metadata.llm_usage.cache_read_input_tokens"> · <span class="text-teal-500">cache {{ formatTokenCount(item.item_metadata.llm_usage.cache_read_input_tokens) }} hit<template v-if="item.item_metadata.llm_usage.cache_creation_input_tokens"> / {{ formatTokenCount(item.item_metadata.llm_usage.cache_creation_input_tokens) }} write</template></span></template><template v-if="item.item_metadata.llm_usage.tokens_per_second"> · {{ item.item_metadata.llm_usage.tokens_per_second.toFixed(1) }} t/s</template>
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Privacy Lockdown already explains local model setup at the composer. -->
          <template v-else-if="item.item_type === 'error' && isLLMSetupError(item) && privacyLockdownActive"></template>

          <!-- Error: left-aligned -->
          <!-- LLM not configured (OOBE setup prompt) -->
          <div v-else-if="item.item_type === 'error' && isLLMSetupError(item)" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="rounded-lg max-w-xs overflow-hidden p-[1px] bg-gradient-to-r from-teal-600/40 via-cyan-500/40 to-indigo-500/40">
                <div class="bg-surface-elevated rounded-lg overflow-hidden">
                  <div class="flex items-center gap-2 px-3.5 py-2 border-b border-edge-subtle">
                    <div class="p-1 rounded-md bg-teal-600/15 flex-shrink-0">
                      <SparklesIcon class="w-3.5 h-3.5 text-teal-400" />
                    </div>
                    <span class="text-sm font-medium stimma-cloud-text">{{ hasNoStimmaBalance ? 'Out of Credits' : 'Stimma needs AI to work' }}</span>
                  </div>
                  <div class="px-3.5 py-3 space-y-3">
                    <p v-if="hasNoStimmaBalance" class="text-sm text-content-secondary text-center">You're out of Stimma credits.</p>
                    <p v-else class="text-sm text-content-secondary text-center">Connect AI to use the agent.</p>
                    <a
                      v-if="hasNoStimmaBalance"
                      href="#"
                      @click.prevent="openAddBalance"
                      class="flex items-center justify-center gap-2 px-3 py-2 rounded-lg bg-gradient-to-r from-teal-600 via-cyan-500 to-indigo-500 hover:from-teal-500 hover:via-cyan-400 hover:to-indigo-400 transition-all text-white text-sm font-medium w-full"
                    >
                      Add credits
                    </a>
                    <button
                      v-else
                      @click="openAISettings"
                      class="flex items-center justify-center gap-2 px-3 py-2 rounded-lg border border-edge bg-transparent hover:bg-overlay-subtle transition-colors text-content-secondary hover:text-content text-sm font-medium w-full"
                    >
                      Connect AI
                    </button>
                    <button
                      v-if="hasNoStimmaBalance"
                      @click="openAISettings"
                      class="block w-full text-center text-xs text-content-muted hover:text-content-secondary transition-colors"
                    >AI connections</button>
                    <div v-if="hasNoStimmaBalance" class="text-center"><RedeemCodeLink /></div>
                  </div>
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- No balance (signed in, no spendable balance) -->
          <div v-else-if="item.item_type === 'error' && INSUFFICIENT_BALANCE_ERROR_TYPES.has(item.item_metadata?.error_type)" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="rounded-lg max-w-xs overflow-hidden p-[1px] bg-gradient-to-r from-teal-600/40 via-cyan-500/40 to-indigo-500/40">
                <div class="bg-surface-elevated rounded-lg overflow-hidden">
                  <div class="flex items-center gap-2 px-3.5 py-2 border-b border-edge-subtle">
                    <div class="p-1 rounded-md bg-teal-600/15 flex-shrink-0">
                      <SparklesIcon class="w-3.5 h-3.5 text-teal-400" />
                    </div>
                    <span class="text-sm font-medium stimma-cloud-text">Out of Credits</span>
                  </div>
                  <div class="px-3.5 py-3 space-y-3">
                    <p class="text-sm text-content-secondary text-center">You're out of Stimma credits.</p>
                    <a
                      href="#"
                      @click.prevent="openAddBalance"
                      class="flex items-center justify-center gap-2 px-3 py-2 rounded-lg bg-gradient-to-r from-teal-600 via-cyan-500 to-indigo-500 hover:from-teal-500 hover:via-cyan-400 hover:to-indigo-400 transition-all text-white text-sm font-medium w-full"
                    >
                      Add credits
                    </a>
                    <button
                      @click="refreshAccountAndRetry"
                      :disabled="accountRefreshing"
                      class="block w-full text-center text-xs text-content-muted hover:text-content-secondary transition-colors"
                    >{{ accountRefreshing ? 'Checking...' : 'I added credits' }}</button>
                    <button
                      @click="openAISettings"
                      class="block w-full text-center text-xs text-content-muted hover:text-content-secondary transition-colors"
                    >AI connections</button>
                    <div class="text-center"><RedeemCodeLink /></div>
                    <ChatErrorDisclosure :raw="getRawErrorDetails(item)" />
                  </div>
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Quota exceeded error (Stimma Cloud) -->
          <div v-else-if="item.item_type === 'error' && item.item_metadata?.error_type === 'quota_exceeded'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="rounded-lg max-w-lg overflow-hidden p-[1px] bg-gradient-to-r from-teal-600/40 via-cyan-500/40 to-indigo-500/40">
                <div class="bg-surface-elevated rounded-lg overflow-hidden">
                  <div class="flex items-center gap-2 px-3.5 py-2 border-b border-edge-subtle">
                    <div class="p-1 rounded-md bg-teal-600/15 flex-shrink-0">
                      <ExclamationTriangleIcon class="w-3.5 h-3.5 text-teal-400" />
                    </div>
                    <span class="text-sm font-medium stimma-cloud-text">Usage Limit Reached</span>
                  </div>
                  <div class="px-3.5 py-3 space-y-3">
                    <p class="text-sm text-content-secondary">Usage limit reached — try again later.</p>
                    <a
                      href="#"
                      @click.prevent="openCloudDashboard"
                      class="inline-flex items-center gap-1 text-xs stimma-cloud-text hover:opacity-80 transition-opacity"
                    >Manage account</a>
                    <ChatErrorDisclosure :raw="getRawErrorDetails(item)" />
                  </div>
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Content filtered error -->
          <div v-else-if="item.item_type === 'error' && item.item_metadata?.error_type === 'content_filtered'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="rounded-lg max-w-lg overflow-hidden p-[1px] bg-gradient-to-r from-amber-500/40 via-orange-500/40 to-red-500/40">
                <div class="bg-surface-elevated rounded-lg overflow-hidden">
                  <div class="flex items-center gap-2 px-3.5 py-2 border-b border-edge-subtle">
                    <div class="p-1 rounded-md bg-amber-500/15 flex-shrink-0">
                      <ShieldExclamationIcon class="w-3.5 h-3.5 text-amber-400" />
                    </div>
                    <span class="text-sm font-medium text-amber-300">Content Guidelines</span>
                  </div>
                  <div class="px-3.5 py-3 space-y-3">
                    <p class="text-sm text-content-secondary">{{ item.item_metadata?.error_summary || item.message_text }}</p>
                    <ChatErrorDisclosure :raw="getRawErrorDetails(item)" />
                  </div>
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Generic error -->
          <div v-else-if="item.item_type === 'error'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="bg-surface/80 rounded-lg border border-red-500/30 max-w-lg overflow-hidden">
                <div class="flex items-center gap-2 px-3.5 py-2 border-b border-red-500/15 bg-red-500/[0.06]">
                  <div class="p-1 rounded-md bg-red-500/15 flex-shrink-0">
                    <ExclamationTriangleIcon class="w-3.5 h-3.5 text-red-400" />
                  </div>
                  <span class="text-sm font-medium text-red-400">Error</span>
                </div>
                <div class="px-3.5 py-2.5 space-y-3">
                  <div class="text-sm text-content-secondary">{{ item.item_metadata?.error_summary || GENERIC_CHAT_ERROR_MESSAGE }}<template v-if="isChatGPTLimit(item) && item.item_metadata?.resets_at"> Resets at {{ formatResetTime(item.item_metadata.resets_at) }}.</template></div>
                  <!-- OpenAI's rules: on a ChatGPT plan limit, Manage usage is the main action. -->
                  <div v-if="isChatGPTLimit(item) && manageUsageUrl('chatgpt')" class="flex flex-wrap items-center gap-2" data-testid="chatgpt-limit-actions">
                    <Button variant="secondary" size="sm" @click="openManageUsage('chatgpt')">Manage usage</Button>
                    <Button v-if="isLastChatItem(item)" variant="ghost" size="sm" :disabled="agentRunning || agentPlanning || sending" @click="retryAfterError">Try again</Button>
                  </div>
                  <div v-else-if="isLastChatItem(item)">
                    <button
                      type="button"
                      @click="retryAfterError"
                      :disabled="agentRunning || agentPlanning || sending"
                      class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-red-500/40 bg-red-500/10 text-red-300 hover:bg-red-500/15 hover:text-red-200 disabled:opacity-50 disabled:cursor-not-allowed text-xs font-medium transition-colors"
                    >
                      <ArrowPathIcon class="w-3.5 h-3.5" />
                      Try again
                    </button>
                    <button
                      v-if="item.item_metadata?.error_type?.startsWith('provider_') || item.item_metadata?.error_type === 'signed_out'"
                      type="button"
                      @click="openAISettings"
                      class="ml-2 inline-flex items-center px-2.5 py-1 rounded-md bg-overlay-light text-content-secondary hover:text-content text-xs font-medium transition-colors"
                    >{{ item.item_metadata?.error_type === 'signed_out' ? 'Sign in' : 'AI connections' }}</button>
                  </div>
                  <ChatErrorDisclosure :raw="getRawErrorDetails(item)" />
                </div>
              </div>
            </ChatItemWrapper>
          </div>

          <!-- System: left-aligned, can expand -->
          <div v-else-if="item.item_type === 'system'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <!-- Plan visualization if this is a plan item -->
              <div
                v-if="hasPlanData(item)"
                class="bg-surface/80 rounded-lg border border-edge-subtle overflow-hidden transition-all duration-200"
                :class="isPlanExpanded(item.id) ? 'min-w-[520px]' : ''"
              >
                <!-- Plan header -->
                <div
                  class="flex items-center justify-between px-3.5 py-2 border-b border-blue-500/15 bg-blue-500/[0.06] cursor-pointer select-none"
                  @click="togglePlanExpanded(item.id)"
                >
                  <div class="flex items-center gap-2">
                    <div class="p-1 rounded-md bg-blue-500/15 flex-shrink-0">
                      <ListBulletIcon class="w-3.5 h-3.5 text-blue-500" />
                    </div>
                    <span class="text-sm font-medium text-blue-400">Plan</span>
                    <ChevronRightIcon
                      class="w-3.5 h-3.5 text-content-muted transition-transform duration-200 flex-shrink-0"
                      :class="{ 'rotate-90': isPlanExpanded(item.id) }"
                    />
                  </div>
                  <button
                    v-if="isPlanExpanded(item.id)"
                    @click.stop="toggleRawPlan(item.id)"
                    class="text-xs font-semibold transition-colors select-none"
                    :class="rawPlanItemIds.has(item.id) ? 'text-blue-400' : 'text-content-muted hover:text-content-secondary'"
                  >Raw</button>
                </div>
                <!-- Plan body (collapsible) -->
                <div v-show="isPlanExpanded(item.id)" class="px-3.5 py-3">
                  <!-- Raw JSON view -->
                  <pre v-if="rawPlanItemIds.has(item.id)" class="text-xs whitespace-pre-wrap break-words font-mono text-content-muted max-h-96 overflow-y-auto custom-scrollbar select-text">{{ JSON.stringify(getPlanData(item), null, 2) }}</pre>
                  <!-- Visual plan -->
                  <PlanVisualization
                    v-else
                    :key="`plan-${item.id}-${nodeStatesKey}`"
                    :plan="getPlanData(item)"
                    :execution-state="getMergedExecutionState(item)"
                  />
                </div>
              </div>
              <!-- Notepad display -->
              <NotepadDisplay
                v-else-if="hasNotepadData(item)"
                :tasks="parseNotepadData(item).tasks"
                :scratchpad="parseNotepadData(item).scratchpad"
              />
              <!-- Regular system message -->
              <div v-else class="bg-surface text-content-tertiary rounded-lg px-4 py-2 text-sm">
                {{ item.message_text }}
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Tool Call (fallback — most are absorbed into activity groups) -->
          <div v-else-if="item.item_type === 'tool_call'" class="flex justify-start">
            <div class="activity-group">
              <details class="activity-details inline-block">
                <summary class="activity-summary" style="display: inline-flex;">
                  <ChevronRightIcon class="activity-chevron" />
                  <span v-if="getToolCallStatus(item) === 'running' && activityLive" class="activity-pulse"></span>
                  <span class="activity-tool-name">{{ getToolCallDisplayName(item) }}</span>
                  <span v-if="getToolCallStatus(item) === 'failed'" :class="ACTIVITY_FAILED_BADGE_CLASS">failed</span>
                </summary>
                <div v-if="getToolCallDetails(item)" class="activity-step-content mt-1">
                  <div v-if="getToolCallDetailKind(item) === 'code'" class="activity-code-block">
                    <pre class="text-sm leading-6 select-text"><code v-html="renderHighlightedCode(getToolCallDetails(item), getToolCallLanguage(item))" /></pre>
                  </div>
                  <div v-else-if="getToolCallDetailKind(item) === 'json'" class="activity-code-block">
                    <pre class="text-xs text-content-secondary whitespace-pre-wrap json-highlighted select-text" v-html="formatToolCallJson(item)"></pre>
                  </div>
                  <div v-else class="text-sm text-content-secondary whitespace-pre-wrap break-words select-text">{{ getToolCallDetails(item) }}</div>
                </div>
              </details>
            </div>
          </div>

          <!-- Tool Result - show errors only when NOT inside an activity group -->
          <div
            v-else-if="item.item_type === 'tool_result' && item.tool_result?.error && !isToolResultInActivityGroup(item)"
            class="flex justify-start"
          >
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="bg-surface/80 rounded-lg border border-red-500/30 overflow-hidden">
                <div class="flex items-center gap-2 px-3.5 py-2 border-b border-red-500/15 bg-red-500/[0.06]">
                  <div class="p-1 rounded-md bg-red-500/15 flex-shrink-0">
                    <ExclamationTriangleIcon class="w-3.5 h-3.5 text-red-400" />
                  </div>
                  <span class="text-sm font-medium text-red-400">Tool error</span>
                </div>
                <div class="px-3.5 py-2.5 text-sm text-content-secondary">
                  {{ item.tool_result.description || item.tool_result.error }}
                </div>
              </div>
            </ChatItemWrapper>
          </div>
          <template v-else-if="item.item_type === 'tool_result'"></template>

          <!-- Media Display: left-aligned, expands as needed. Artifact revisions
               belonging to this chat's staged asset collapse to a compact
               version chip (Mock A/B) — clicking navigates the stage, or
               reopens it if the user closed it. -->
          <FileChips v-else-if="item.item_type === 'file_display'" :files="sharedFiles(item)" :chat-id="chatId" :selected="artifactStage.stageOpen.value ? artifactStage.workspaceFile.value : null" @refreshed="refreshStagedFile" @preview="previewWorkspaceFile" @attach="attachWorkspaceFile" @save="saveWorkspaceFile" />
          <!-- A version the person saved by hand sits on their side. -->
          <div v-else-if="item.item_type === 'media_display'" class="flex" :class="[isUserArtifactItem(item) ? 'justify-end' : 'justify-start', { 'w-full': !getStagedItemArtifact(item) && !getSheetItem(item) && !getElementItem(item) }]">
            <ChatItemWrapper
              :class="getStagedItemArtifact(item) || getSheetItem(item) || getElementItem(item) ? '' : 'w-full'"
              :item-id="item.id"
              :sent-at="item.created_at"
              :align="isUserArtifactItem(item) ? 'right' : 'left'"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <ElementChatChip
                v-if="getElementItem(item)"
                :artifact="getElementItem(item).artifact"
                :media-id="getElementItem(item).mediaId"
                :latest="latestElementItemIds.has(item.id)"
                :in-panel="!narrow && artifactStage.stageOpen.value && !artifactStage.workspaceFile.value && artifactStage.viewedRevisionId.value === getElementItem(item).artifact.revision_id"
                @click="openElementFromChat(getElementItem(item))"
              />
              <SheetChatChip
                v-else-if="getSheetItem(item)"
                :artifact="getSheetItem(item).artifact"
                :media-id="getSheetItem(item).mediaId"
                :latest="latestSheetItemIds.has(item.id)"
                :in-panel="!narrow && artifactStage.stageOpen.value && !artifactStage.workspaceFile.value && artifactStage.assetId.value === getSheetItem(item).artifact.asset_id"
                @click="openSheetFromChat(getSheetItem(item))"
              />
              <ArtifactVersionChip
                v-else-if="getStagedItemArtifact(item)"
                :artifact="getStagedItemArtifact(item)"
                :revision="artifactStage.findRevision(getStagedItemArtifact(item).revision_id)"
                :is-current="!artifactStage.workspaceFile.value && artifactStage.viewedRevisionId.value === getStagedItemArtifact(item).revision_id"
                :is-latest="artifactStage.latestRevisionId.value === getStagedItemArtifact(item).revision_id"
                @click="selectArtifactChip(getStagedItemArtifact(item))"
              />
              <MediaDisplay
                v-else
                :display-data="parseMediaDisplayData(item)"
                :chat-item-id="item.id"
                :show-role="item.show_role"
                @view-image="(mediaId, slot) => openFromMediaDisplay(item, mediaId, slot)"
                @show-job-info="showJobInfoById"
              />
            </ChatItemWrapper>
          </div>

          <!-- Progress Display: progress bar + thumbnail previews -->
          <div v-else-if="item.item_type === 'progress_display'" class="flex justify-start w-1/2 min-w-[280px]">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <ProgressDisplay
                :display-data="parseProgressDisplayData(item)"
                @view-image="(mediaId, slot) => openSlideshow(mediaId, item.id, slot)"
              />
            </ChatItemWrapper>
          </div>

          <!-- Grid Generation: displays grid progress and results -->
          <div v-else-if="item.item_type === 'grid_generation'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <GridGenerationDisplay
                :display-data="parseGridGenerationData(item)"
                :chat-item-id="item.id"
                @view-image="(mediaId, slot) => openSlideshow(mediaId, item.id, slot)"
                @view-grid="(mediaId) => openSlideshow(mediaId, item.id, 'grid')"
              />
            </ChatItemWrapper>
          </div>

          <!-- Scored Results: shows images with their scores -->
          <div v-else-if="item.item_type === 'scored_results'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <ScoredResultsDisplay
                :scored-data="parseScoredResultsData(item)"
                @view-image="(mediaId, slot) => openSlideshow(mediaId, item.id, slot)"
              />
            </ChatItemWrapper>
          </div>

          <!-- Analysis Result: left-aligned, for text analysis output -->
          <div v-else-if="item.item_type === 'analysis_result'" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <AnalysisResult
                :analysis-data="parseAnalysisData(item)"
                @view-image="(mediaId, slot) => openSlideshow(mediaId, item.id, slot)"
              />
            </ChatItemWrapper>
          </div>

          <!-- HITL Request: left-aligned, can expand -->
          <div v-else-if="item.item_type === 'hitl_request' && shouldShowHITLRequest(item)" class="flex justify-start">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              :class="docked || agentPanel || isCompact || artifactStage.stageOpen.value ? 'w-full min-w-0' : ''"
              align="left"
              :show-actions="true"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <!-- Active: show full interactive UI -->
              <HITLContainer
                v-if="isActiveHITLRequest(item)"
                :fit="docked || agentPanel || isCompact || artifactStage.stageOpen.value"
                :chat-id="chat?.id ?? chatId"
                :request-item-id="item.id"
                :action="parseHITLAction(item)"
                @responded="handleHITLResponded"
                @view-image="(mediaId, slot) => openSlideshow(mediaId, item.id, slot)"
              />
              <!-- Completed plan approval: show plan with approved status -->
              <div v-else-if="parseHITLAction(item)?.type === 'plan_approval'" class="bg-surface/80 rounded-lg p-3 border border-edge-subtle">
                <PlanApproval
                  :prompt="parseHITLAction(item)?.prompt || ''"
                  :plan-data="parseHITLAction(item)?.plan_data"
                  :completed="true"
                  :approved="findHITLResponse(item)?.approved"
                />
              </div>
              <!-- Completed v2_tool_permission: compact resolved state -->
              <div v-else-if="parseHITLAction(item)?.type === 'v2_tool_permission'" class="bg-surface/80 rounded-lg p-3 border border-edge-subtle">
                <V2PermissionPrompt
                  :action="parseHITLAction(item)"
                  :completed="true"
                  :response="findHITLResponse(item)"
                />
              </div>
              <!-- Completed ask_user: compact question/answer summary -->
              <div v-else-if="parseHITLAction(item)?.type === 'ask_user'" class="bg-surface/80 rounded-lg p-3 border border-edge-subtle" :class="docked || agentPanel || isCompact ? 'min-w-0' : 'min-w-[420px]'">
                <AskUserPrompt
                  :action="parseHITLAction(item)"
                  :completed="true"
                  :response="findHITLResponse(item)"
                  @view-image="(mediaId, slot) => openSlideshow(mediaId, item.id, slot)"
                />
              </div>
            </ChatItemWrapper>
          </div>

          <!-- Completed HITL requests that we don't display individually -->
          <template v-else-if="item.item_type === 'hitl_request'"></template>

          <!-- HITL Response - hidden (completed HITL displayed inline above) -->
          <template v-else-if="item.item_type === 'hitl_response'"></template>

          <!-- Where the conversation was made smaller to fit the context window -->
          <div v-else-if="item.item_type === 'context_compaction'" class="flex items-center gap-3 py-2" role="separator">
            <div class="flex-1 h-px bg-edge"></div>
            <span
              class="text-[11px] text-content-muted"
              :class="{ 'animate-pulse': compactionNotice(item).running }"
              :title="compactionNotice(item).title"
            >{{ compactionNotice(item).text }}</span>
            <div class="flex-1 h-px bg-edge"></div>
          </div>

          <!-- Skill injection - subtle indicator (legacy items carry stimpack_* metadata keys) -->
          <div v-else-if="item.item_type === 'stimpack_injection'" class="flex justify-center py-1">
            <span class="text-[11px] text-content-muted italic">Activated skill: {{ item.item_metadata?.skill_display_name || item.item_metadata?.skill_name || item.item_metadata?.stimpack_display_name || item.item_metadata?.stimpack_name || 'unknown' }}</span>
          </div>

          <!-- Empty assistant message (skip) -->
          <template v-else-if="item.item_type === 'assistant_message'">
            <!-- Intentionally empty - no content to display yet -->
          </template>

          <!-- Unknown type -->
          <div v-else class="flex justify-center">
            <ChatItemWrapper
              :item-id="item.id"
              :sent-at="item.created_at"
              align="left"
              @branch="branchFromHere(item.id)" @delete-from-here="deleteFromHere(item.id)"
              @delete="deleteItem(item.id)"
              @debug="showDebugForItem(item.id)"
            >
              <div class="bg-surface text-content-muted rounded-lg px-4 py-2 text-sm">
                {{ item.item_type }}
              </div>
            </ChatItemWrapper>
          </div>
          </div>

          <PendingUserMessages
            v-if="pendingMessages.length > 0"
            :messages="pendingMessages"
            @retract="retractPendingMessage"
          />

          <!-- Typing indicator when agent is actively running -->
          <div v-if="showAgentTypingIndicator" class="flex justify-start">
            <div class="bg-surface text-content-tertiary rounded-lg px-4 py-3">
              <div class="flex items-center gap-2">
                <div class="flex items-center gap-1">
                  <span class="typing-dot"></span>
                  <span class="typing-dot"></span>
                  <span class="typing-dot"></span>
                </div>
                <!-- Show running tool names -->
                <span v-if="runningNodes.length > 0" class="text-xs text-content-muted">
                  {{ uniqueRunningNodeNames.join(', ') }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>
      </template>
    </div>

    <!-- Dev mode: session token usage bar -->
    <div v-if="devModeRef && sessionTokenTotals.turns > 0" class="px-4 py-1 flex-shrink-0 flex items-center gap-3 text-[10px] font-mono text-content-muted border-t border-edge bg-surface/50">
      <span v-if="sessionTokenTotals.model" class="text-content-secondary">{{ sessionTokenTotals.model }}</span>
      <span>{{ formatTokenCount(sessionTokenTotals.prompt_tokens) }} in / {{ formatTokenCount(sessionTokenTotals.completion_tokens) }} out<template v-if="sessionTokenTotals.reasoning_tokens"> / {{ formatTokenCount(sessionTokenTotals.reasoning_tokens) }} reasoning</template></span>
      <span v-if="sessionTokenTotals.cache_read_input_tokens" class="text-teal-500">cache {{ formatTokenCount(sessionTokenTotals.cache_read_input_tokens) }} hit<template v-if="sessionTokenTotals.cache_creation_input_tokens"> / {{ formatTokenCount(sessionTokenTotals.cache_creation_input_tokens) }} write</template></span>
      <span v-if="sessionTokenTotals.avg_tps" class="text-content-secondary">{{ sessionTokenTotals.avg_tps.toFixed(1) }} t/s avg</span>
      <span class="text-content-muted/60">{{ sessionTokenTotals.turns }} {{ sessionTokenTotals.turns === 1 ? 'turn' : 'turns' }}<template v-if="hasMore"> · loaded history</template></span>
      <!-- Context window meter — centered between left stats and right quota -->
      <div v-if="llmUsage?.context_tokens" class="ml-auto flex items-center gap-1.5">
        <span :class="tokenUsagePercent > 90 ? 'text-red-400' : tokenUsagePercent > 70 ? 'text-amber-400' : 'text-content-muted'">ctx {{ formatTokenCount(llmUsage.context_tokens) }}/{{ formatTokenCount(contextLimit) }}</span>
        <div class="w-12 h-1 bg-black/10 dark:bg-white/15 rounded-full overflow-hidden">
          <div class="h-full rounded-full transition-all duration-300" :class="tokenUsagePercent > 90 ? 'bg-red-500' : tokenUsagePercent > 70 ? 'bg-amber-500' : 'bg-blue-500'" :style="{ width: tokenUsagePercent + '%' }"></div>
        </div>
      </div>
    </div>

    <!-- Input Area -->
    <div class="px-page pb-4 pt-1 compact:pb-3 flex-shrink-0">
      <!-- Same column as the transcript above, so the composer lines up with it. -->
      <div class="mx-auto w-full" :class="chatColumnClass">
      <div
        v-if="chatInterrupted"
        class="mb-2 flex items-center justify-between gap-3 px-3 py-2 rounded-md border border-amber-500/40 bg-amber-500/[0.08]"
      >
        <div class="flex items-center gap-2 min-w-0">
          <ExclamationTriangleIcon class="w-4 h-4 text-amber-600 dark:text-amber-400 flex-shrink-0" />
          <span class="text-sm text-amber-700 dark:text-amber-300 truncate">Interrupted by app restart</span>
        </div>
        <button
          @click="continueAfterInterrupt"
          class="flex-shrink-0 px-3 py-1 text-xs font-medium rounded-md bg-amber-500/20 hover:bg-amber-500/30 text-amber-700 dark:text-amber-200 border border-amber-500/40 transition-colors"
        >
          Continue
        </button>
      </div>
      <div
        v-if="modelUnavailableMessage && !privacyLockdownActive && !noUsableChatModels && !showingConnectCloudCta"
        class="mb-2 text-xs text-amber-500"
      >
        {{ modelUnavailableMessage }}
      </div>
      <div v-else-if="modelStandInNote" class="mb-2 text-xs text-content-muted" data-testid="chat-model-stand-in">
        {{ modelStandInNote }}
      </div>
      <div v-if="imageUnsupportedMessage" class="mb-2 text-xs text-amber-500">
        {{ imageUnsupportedMessage }}
      </div>
      <!-- Strips docked on the composer form one stack: rounded once at the top,
           and one hairline between every strip and above the composer. -->
      <div v-if="composerDocked" class="rounded-t-lg overflow-hidden divide-y divide-edge-subtle">
        <ChatAgentsBar v-if="agentsDocked" :key="chatId" :agents="agents" :chat-id="chatId"
          :panel-id="agentPanelId" :stopping="stoppingAgents" @open="openAgent" @stop="stopAgentTask" />
        <ChatActivityStrip
          v-if="activityDocked"
          :timers="agentTimers"
          :tasks="runningBackgroundTasks"
          :chat-id="chatId"
          @cancel-timer="cancelAgentTimer"
          @stop="stopBackgroundTask"
          @view="mediaId => openSlideshow(mediaId)"
          @view-list="openMemberSlideshow"
        />
        <MediaSelectionBar v-if="mediaCollections.selection.selecting.value" class="rounded-t-none" />
      </div>
      <ChatInputBox
        ref="chatInputBoxRef"
        :attached-top="composerDocked"
        :project-id="chat ? (chat.project_id ?? null) : undefined"
        :chat-id="chatId"
        :draft="composerDraft"
        :attachments="inputAttachments"
        :voice-surface="chat?.flow_id ? 'flow_chat' : 'main_chat'"
        :agent-mentions="!!agentChatId"
        :placeholder="chat?.flow_id ? 'Type a message, or reference flow items...' : undefined"
        :disabled="sending"
        :agent-unavailable="noUsableChatModels"
        @update:attachments="inputAttachments = $event"
        @attach-workspace-file="attachDroppedWorkspaceFile"
        @submit="handleEnterKey"
        @keydown="handleKeyDown"
      >
        <template #context-header>
          <slot name="context-header"><ProductionRefTray :chat-id="chatId" /></slot>
        </template>
        <template #toolbar-extra>
          <SkillsMenuButton
            :skills="eligibleSkills"
            :active-keys="invokedSkillKeySet"
            :invoking="invokingSkillName"
            @activate="activateSkill"
          />
        </template>
        <template #model-picker>
          <ChatModelPicker
            v-if="showModelPicker"
            :model-slug="chat.model_slug"
            :run-model-slug="chatModelInUseKnown ? chatModelInUse.run_model_slug : null"
            :reasoning-effort="chat.reasoning_effort"
            :chat-id="chatId"
            :project-id="chat.project_id"
            :disabled="noUsableChatModels"
            disabled-label="Model unavailable"
            @update:model-slug="updateChatModel"
            @update:reasoning-effort="effort => chat.reasoning_effort = effort"
          />
        </template>
        <template #actions="{ text, uploading }">
          <template v-if="showStopButton">
            <!-- While the agent works, a message steers into the running turn. -->
            <SendButton
              v-if="text.trim() || inputAttachments.length > 0 || hasRecalledSelectedMedia"
              :disabled="uploading || isChatModelUnavailable || Boolean(imageUnsupportedMessage)"
              title="Send"
              @click="steerComposerMessage()"
            />
            <SendButton icon="stop" title="Stop" @click="stopAgent" />
          </template>
          <SendButton
            v-else
            :disabled="(!text.trim() && inputAttachments.length === 0 && !hasRecalledSelectedMedia) || uploading || sending || isChatModelUnavailable || Boolean(imageUnsupportedMessage)"
            :title="modelUnavailableMessage || (uploading ? 'Uploading…' : 'Send')"
            @click="sendMessage()"
          />
        </template>
      </ChatInputBox>
      </div>
    </div>

    <StopGeneratingDialog
      :show="stopGeneratingCount > 0"
      :in-progress="stopGeneratingCount"
      @choose="keep => handleStopGeneratingChoice(keep)"
      @dismiss="cancelPendingStopAction()"
    />

    <!-- Delete Confirmation Modal -->
    <ConfirmModal
      :show="showDeleteModal"
      title="Delete chat"
      :message="deleteConfirmMessage"
      confirm-text="Delete"
      cancel-text="Cancel"
      @confirm="deleteChat"
      @cancel="showDeleteModal = false"
    />


    <!-- Job Info Modal -->
    <JobInfoModal
      :show="showJobInfoModal"
      :job="selectedJob"
      @close="closeJobModals"
    />

    <!-- Job Error Modal -->
    <JobErrorModal
      :show="showJobErrorModal"
      :job="selectedJob"
      @close="closeJobModals"
      @retry="retryJob"
      @dismiss="dismissJob"
    />

    <!-- Trace Modal -->
    <TraceModal
      :show="showTraceModal"
      :chat-id="chatId"
      :trace-id="selectedTraceId"
      :plan-id="tracePlanId"
      :tool-call-id="traceToolCallId"
      @close="showTraceModal = false; selectedTraceId = null; tracePlanId = null; traceToolCallId = null"
    />

        </div>

        <!-- Settings Panel (toggle visibility from header) — suppressed when embedded -->
        <ChatSettingsPanel
          v-if="chat && !narrow"
          class="compact:absolute compact:inset-0 compact:z-chrome compact:border-l-0"
          :chat-id="chat.id"
          :visible="settingsPanelVisible"
        />
      </div>
    </div>
      <aside v-if="agentPanelId && !narrow" class="agent-panel min-w-0 shrink-0 border-l border-edge-subtle bg-base" aria-label="Agent chat">
        <ChatView :key="agentPanelId" :chat-id="agentPanelId" agent-panel @close-agent="agentPanelId = null" />
      </aside>
      <!-- Artifact stage (standalone only): sits to the right of the chat column.
           It slides in/out along the right edge at its final width while the chat
           column is squeezed/released in step (transition on flex-grow, same
           duration). During the slide the stage is lifted out of the flex flow
           (see freezeStage*) so its width never changes mid-animation. -->
      <template v-if="!narrow || (embedded && artifactStage.workspaceFile.value)">
        <div
          v-if="artifactStage.stageOpen.value"
          class="w-1 border-l border-edge-subtle flex-shrink-0 cursor-col-resize select-none hover:bg-accent/40 active:bg-accent/60 transition-colors compact:hidden"
          @mousedown="artifactStage.startResize"
        />
        <Transition name="stage" @enter="freezeStageForEnter" @after-enter="unfreezeStage" @enter-cancelled="unfreezeStage" @before-leave="freezeStageForLeave">
          <div
            v-if="artifactStage.stageOpen.value && artifactStage.collectionItemId.value != null"
            :ref="el => { mediaCollections.panel.target.value = el }"
            class="flex min-w-[320px] flex-1 flex-col overflow-hidden bg-matte compact:absolute compact:inset-0 compact:z-chrome compact:min-w-0"
          />
          <ArtifactStage
            :active="!slideshowState.active"
            v-else-if="artifactStage.stageOpen.value"
            :agent-working="agentRunning || agentPlanning"
            class="min-w-[320px] compact:absolute compact:inset-0 compact:z-chrome compact:min-w-0"
            :workspace-file="artifactStage.workspaceFile.value"
            :chat-id="chatId"
            :project-id="chat ? (chat.project_id ?? null) : undefined"
            @attach-file="attachWorkspaceFile"
            @save-file="saveWorkspaceFile"
            :asset="artifactStage.asset.value"
            :revisions="artifactStage.revisions.value"
            :viewed-revision-id="artifactStage.viewedRevisionId.value"
            :viewed-revision="artifactStage.viewedRevision.value"
            :latest-revision-id="artifactStage.latestRevisionId.value"
            :on-newest="artifactStage.onNewest.value"
            :loading="artifactStage.loading.value"
            @close="artifactStage.close"
            @select-revision="artifactStage.viewRevision"
            @jump-newest="artifactStage.jumpToNewest"
            @set-latest="artifactStage.setAsLatest"
            @open-slideshow="openArtifactSlideshow"
            @open-members="openMemberSlideshow"
            @controls-saved="onControlsSaved"
            @refer-item="referVideoItem"
          />
        </Transition>
      </template>
    </div>

    <!-- Slideshow Mode: mounted at the view root (not inside the chat column) so it
         covers the artifact stage as well, like every other view's inline slideshow -->
    <SlideshowMode
      v-if="slideshowState.active"
      :total-count="sheetSlideshow ? sheetSlideshow.list.length : artifactSlideshow ? artifactSlideshow.length : liveChatMediaIds.length"
      :live-item-ids="sheetSlideshow ? sheetSlideshowKeys : artifactSlideshow ? artifactSlideshow.map(entry => entry.key) : liveChatMediaEntries.map(entry => entry.key)"
      :item-labels="sheetSlideshow ? sheetSlideshowLabels : artifactSlideshow ? artifactSlideshowLabels : chatMediaLabels"
      :start-index="slideshowState.startIndex"
      :page-provider="slideshowState.pageProvider"
      :inline="!docked"
      @update:index="onSlideshowIndex"
      @close="closeSlideshow"
      :container-type="sheetSlideshow ? 'sheet' : null"
      :context-key="slideshowContextKey"
      @compare-with-source="handleCompareFromSlideshow"
    >
      <template v-if="sheetReviewing || artifactVersions" #context="{ part, item, compact, matte, goTo }">
        <template v-if="part === 'end'">
          <SheetSlideshowContext v-if="sheetReviewing" :sheet="sheetSlideshow.sheet" :entry="sheetSlideshowEntry(item)" :compact="compact" :matte="matte" />
          <ArtifactSlideshowVersion
            v-else
            :entries="artifactSlideshow"
            :revisions="artifactStage.revisions.value"
            :latest-revision-id="artifactStage.latestRevisionId.value"
            :item="item"
            :go-to="goTo"
            :compact="compact"
            :matte="matte"
          />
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

    <!-- Context Menu (teleports to body) -->
    <!-- No @refresh handler - chat doesn't need to reload when media is trashed/restored -->
    <!-- But we do need to handle permanent deletes to remove the media from view -->
    <MediaContextMenu @permanent-delete="handleMediaPermanentDelete" />
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted, onUnmounted, onActivated, onDeactivated, watch, nextTick, computed, toRaw, provide, shallowRef } from 'vue'
import { useViewport } from '../composables/useViewport'
import { useBackOverride } from '../composables/useBackOverride'
import { setCompactTitle, setCompactMenu } from '../composables/useCompactChrome'
import RenameSheet from '../components/compact/RenameSheet.vue'
import Sheet from '../components/ui/Sheet.vue'
import ProjectPickerSubmenu from '../components/ProjectPickerSubmenu.vue'
import { BookOpenIcon, ArrowUturnLeftIcon, ArrowsPointingOutIcon, ChatBubbleLeftRightIcon, XMarkIcon } from '@heroicons/vue/24/outline'
import { useRoute, useRouter } from 'vue-router'
import ChatMarkdown from '../components/chat/ChatMarkdown.vue'
import ChatControlStrip from '../components/chat/ChatControlStrip.vue'
import ChatSettingsPanel from '../components/chat/ChatSettingsPanel.vue'
import { MediaImage, AppImage, MediaContextMenu } from '../components/media'
import ChatInputAttachments from '../components/chat/ChatInputAttachments.vue'
import ChatInputBox from '../components/chat/ChatInputBox.vue'
import SendButton from '../components/ui/SendButton.vue'
import Button from '../components/ui/Button.vue'
import { manageUsageUrl, openManageUsage, useAIConnections } from '../composables/useAIConnections'
import { formatResetTime } from '../components/settings/connections/planVendors'
import PendingUserMessages from '../components/chat/PendingUserMessages.vue'
import ChatAgentsBar from '../components/chat/ChatAgentsBar.vue'
import { agentStatus as agentTaskStatus, useChatAgents } from '../composables/useChatAgents'
import ChatActivityStrip from '../components/chat/ChatActivityStrip.vue'
import type { BackgroundTask } from '../components/chat/BackgroundTasksBar.vue'
import type { AgentTimer } from '../components/chat/AgentTimersBar.vue'
import StopGeneratingDialog from '../components/chat/StopGeneratingDialog.vue'
import {
  applyQueueSnapshot,
  getQueueConnectionEpoch,
  getQueueWsRevision,
  useChatLiveState,
  type QueuedMessage,
} from '../composables/useChatLiveState'
import { useChatDock, chatOnScreen, setStageIntent, takeStageIntent } from '../composables/useChatDock'
import { useUnseenActivity } from '../composables/useUnseenActivity'
import ChatDockHeader from '../components/chat/ChatDockHeader.vue'
import { backgroundNoticeText } from '../utils/chatNotices.js'
import { turnOutputMediaIds, turnEndedWithReply, lastSentMediaIds } from '../utils/chatTurn'
import SkillsMenuButton from '../components/chat/SkillsMenuButton.vue'
import FlowRefChip from '../components/flow/FlowRefChip.vue'
import { useFlowReferences, formatReferencesForMessage, parseMessageReferences, type FlowReference } from '../composables/useFlowReferences'
import { getChatDraft, useChatDraft } from '../composables/useChatDraft'
import { makeStorageKey } from '../utils/storageKeys'
import {
  beginInFlightRecall,
  claimRecallForRestore,
  confirmRecalledId,
  consumeRecalledStash,
  endInFlightRecall,
  getPendingRecallToken,
  pendingRecallIds,
  reconcilePendingRecalls,
  removeRecalledStashById,
  upsertRecalledStash,
} from '../utils/recalledQueueStash'
import { flushWorkspace, isServerMode, isWorkspaceReadyFor } from '../utils/workspaceStore'
import { pendingMedia, consumePendingMedia } from '../composables/usePendingMedia'
import { useMediaDetailsModal } from '../composables/useMediaDetailsModal'
import ChatModelPicker from '../components/chat/ChatModelPicker.vue'
import { getApiBase, isDesktop } from '../apiConfig'
import { useCloudAccount } from '../composables/useCloudAccount'
import { usePrivacyLockdown } from '../composables/usePrivacyLockdown'
import { getCachedPin } from '../composables/usePinLock'
import { textClass, bgClass } from '../utils/statusColors'

// Activity-log status badges ("failed" / "running") — colors come from
// statusColors.ts's shared red/blue buckets, not a locally duplicated switch.
const ACTIVITY_FAILED_BADGE_CLASS = `font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded ${bgClass('failed')} ${textClass('failed')}`
const ACTIVITY_RUNNING_BADGE_CLASS = `font-mono text-[10px] font-medium ${textClass('running')}`
// Component name for KeepAlive
defineOptions({
  name: 'ChatView'
})
import MediaDisplay from '../components/chat/MediaDisplay.vue'
import MediaSelectionBar from '../components/chat/MediaSelectionBar.vue'
import { CHAT_MEDIA_COLLECTIONS, useChatMediaCollections } from '../composables/useChatMediaCollections'
import FileChips from '../components/chat/FileChips.vue'
import AudioOr from '../components/chat/AudioOr.vue'
import ElementChatChip from '../components/elements/ElementChatChip.vue'
import ElementAttachmentTile from '../components/elements/ElementAttachmentTile.vue'
import { fileUrl, type WorkspaceFile } from '../utils/fileRefs'
import ArtifactStage from '../components/chat/ArtifactStage.vue'
import { videoEditorOnScreen, withVideoSelection } from '../production/session'
import { canEditVideos, provideVideoEditHost } from '../production/openVideoEditor'
import ProductionRefTray from '../production/ProductionRefTray.vue'
import ArtifactVersionChip from '../components/chat/ArtifactVersionChip.vue'
import SheetChatChip from '../components/sheets/SheetChatChip.vue'
import SheetReviewMessage from '../components/sheets/SheetReviewMessage.vue'
import SheetSlideshowContext from '../components/sheets/SheetSlideshowContext.vue'
import ArtifactSlideshowVersion from '../components/chat/ArtifactSlideshowVersion.vue'
import { pictureAnchor } from '../components/sheets/sheetHtml'
import { starsForKey, versionIndexForKey } from '../utils/slideshowHostKeys'
import { SHEET_SLIDESHOW } from '../components/sheets/useContactSheet'
import { useArtifactStage, parseArtifactMeta, pinnedRevisionFor, CHAT_MIN_WIDTH, PANEL_MIN_WIDTH } from '../composables/useArtifactStage'
import GridGenerationDisplay from '../components/chat/GridGenerationDisplay.vue'
import ProgressDisplay from '../components/chat/ProgressDisplay.vue'
import AnalysisResult from '../components/chat/AnalysisResult.vue'
import ScoredResultsDisplay from '../components/chat/ScoredResultsDisplay.vue'
import ConfirmModal from '../components/ConfirmModal.vue'
import JobInfoModal from '../components/generation/JobInfoModal.vue'
import JobErrorModal from '../components/generation/JobErrorModal.vue'
import SlideshowMode from '../components/SlideshowMode.vue'
import CompareMode from '../components/CompareMode.vue'
import { createInitialMessageConsumer } from '../utils/initialMessage'
import { reconcileChatItems } from '../utils/chatReconcile'
import { useEntityMove } from '../composables/useEntityMove'
import { useCompare } from '../composables/useCompare'
import ConnectionError from '../components/ConnectionError.vue'
import HITLContainer from '../components/hitl/HITLContainer.vue'
import { findHitlResponseItem, hitlResponseData } from '../utils/hitlResponses'
import AskUserPrompt from '../components/hitl/AskUserPrompt.vue'
import PlanApproval from '../components/hitl/PlanApproval.vue'
import V2PermissionPrompt from '../components/hitl/V2PermissionPrompt.vue'
import PlanVisualization from '../components/PlanVisualization.vue'
import NotepadDisplay from '../components/chat/NotepadDisplay.vue'
import TraceModal from '../components/chat/TraceModal.vue'
import { copyToClipboard } from '../utils/clipboard'
import { parseServerTime } from '../utils/timeFormat'
import { addToast, reportActionError } from '../composables/useToasts'
import { useAuth } from '../composables/useAuth'
import { useAvailableModels } from '../composables/useAvailableModels'
import { isAwaitingSwitch, replacementFor } from '../utils/servedChange'
import {
  ClipboardDocumentListIcon,
  ListBulletIcon,
  ArrowPathIcon,
  ChartBarSquareIcon,
  ChevronDownIcon,
  ChevronUpIcon,
  ChevronRightIcon,
  ExclamationTriangleIcon,
  ShieldExclamationIcon,
  SparklesIcon,
  Cog6ToothIcon,
} from '@heroicons/vue/24/outline'
import { useScalableControls } from '../composables/useScalableControls'
import ChatItemWrapper from '../components/chat/ChatItemWrapper.vue'
import ChatErrorDisclosure from '../components/chat/ChatErrorDisclosure.vue'
import { useMediaApi } from '../composables/useMediaApi'
import { useStimpacksApi } from '../composables/useStimpacksApi'
import { useSlideshow } from '../composables/useSlideshow'
import { artifactRevisionEntries, collectChatMedia, collectionRowOf } from '../utils/chatMedia'
import { getMediaType } from '../utils/mediaTypes'
import { getCurrentProfileId, getCurrentDbGuid, isProfileReloading } from '../composables/useProfile'
import { makeProfileKey } from '../utils/storageKeys'
import { useWebSocket } from '../composables/useWebSocket'
import { useRealtimeTopic } from '../composables/useRealtimeTopic'
import { marked } from 'marked'
import { buildChatItemIndex } from '../utils/chatItemIndex'
import { createBoundedTextCache } from '../utils/boundedTextCache'
import { useTheme } from '../composables/useTheme'
import axios from 'axios'
import { devModeRef } from '../appConfig'
import { escapeHtmlAttribute, sanitizeHtml } from '../utils/sanitizeHtml'
import { formatTaskTypeLabel } from '../utils/taskTypeIcons'
import { resolveAgentUnavailableState } from '../utils/agentUnavailableState'
import { modelRejectsImageInput } from '../utils/settingsReadiness'
import RedeemCodeLink from '../components/RedeemCodeLink.vue'

const props = defineProps<{
  // Optional override for chat identity. When provided, this takes precedence
  // over route.params.id so the view can be embedded as a component (e.g.
  // inside the flow sidebar) without owning a route.
  chatId?: number | string | null
  // When true, hide the top control strip so the view fits inside a narrow
  // embedded context. Settings panel toggle is also suppressed since its
  // affordance lives on the control strip.
  embedded?: boolean
  // Shown small in the chat dock: the same chat, with the dock's header in
  // place of the control strip. Things that need room (the artifact stage,
  // settings panel) open the chat full size instead.
  docked?: boolean
  dockWin?: 'row' | 'open'
  agentPanel?: boolean
}>()
defineEmits<{ 'close-agent': [] }>()
// Layout that has no room for side panels: a flow's sidebar or the dock.
const narrow = computed(() => !!props.embedded || !!props.docked || !!props.agentPanel)

const route = useRoute()
const { isCompact, keyboardOpen, dismissKeyboard } = useViewport()
const router = useRouter()
const { getMediaItem, getMediaItemsBatch, getThumbnailUrl } = useMediaApi()
const { listSkills: listSkillsApi } = useStimpacksApi()
const { cloudBaseUrl, cloudUser } = useCloudAccount()
const { privacyLockdownActive } = usePrivacyLockdown()
const { isAuthenticated } = useAuth()
const { models: availableModels, selectableModels, globalDefault, roleDefaults, cloudStatus, loading: modelsLoading, hasFetched: modelsFetched, invalidateCache: invalidateModelCache, fetchModels: fetchAvailableModels, getSelectableModel, getResolvedModel } = useAvailableModels()
const { slideshowState, enterSlideshow, exitSlideshow } = useSlideshow()
const mediaDetailsModal = useMediaDetailsModal()
const { compareState, enterCompare, exitCompare, swapImages: swapCompareImages } = useCompare()

const chatId = ref(resolveChatIdSource())
const chat = ref(null)
const agentChatId = computed(() => chat.value?.id === chatId.value && !props.embedded
  && !chat.value?.flow_id && !chat.value?.generation_settings?.mcp_origin ? chatId.value : null)
const { agents, parent: agentParent, panelId: agentPanelId, stopping: stoppingAgents, stop: stopAgentTask } = useChatAgents(agentChatId)
const items = ref([])
// False while a transcript loads: its newest artifact opens then, and one that was asked for after it.
let transcriptLoaded = false
// Artifact stage: standalone chats only (see props.embedded guard in template
// and sendMessage). Instantiated unconditionally — cheap when there's no
// artifact in the chat — so embedded usage never has to special-case it.
const artifactStage = useArtifactStage(chatId, items, {
  publishPin: !narrow.value,
  hold: (assetId) => {
    if (narrow.value || !videoEditorOnScreen.value) return false
    if (transcriptLoaded) addToast('There is something new to look at', 'info', 8000, { label: 'Open', onClick: () => void artifactStage.openOnAsset(assetId) })
    return true
  },
})
// Small in the dock there's no stage; the chat's pinned revision (if the full
// view is on an older one) is what chips show as current and what a
// follow-up edits.
const dockPinnedRevision = computed(() => (props.docked ? pinnedRevisionFor(chatId.value) : null))
watch(dockPinnedRevision, (pin) => {
  if (pin && pin.assetId === artifactStage.assetId.value) artifactStage.viewRevision(pin.revisionId)
  else if (props.docked) artifactStage.jumpToNewest()
})
// The viewed version's unsaved control changes (from the preview panel or any
// other surface showing it) ride along with the next message.
const viewedControlsItem = computed(() => {
  const rev = artifactStage.viewedRevision.value
  const assetId = artifactStage.assetId.value
  if (props.embedded || !rev || assetId == null || artifactStage.workspaceFile.value || artifactStage.collectionItemId.value != null) return null
  return { ...rev, id: rev.media_id, asset_id: assetId }
})
const viewedControls = useScalableControls(viewedControlsItem)
// The one transcript column: messages, media and composer share it. A chat
// docked beside a tool or flow (embedded) gets the narrower variant.
const chatColumnClass = computed(() => (props.docked ? 'max-w-none' : props.embedded && !isCompact.value ? 'max-w-[640px]' : 'max-w-[880px]'))
useBackOverride(() => !narrow.value && artifactStage.stageOpen.value, artifactStage.close)
function refreshStagedFile(file: WorkspaceFile) {
  const staged = artifactStage.workspaceFile.value
  if (staged?.root === file.root && staged?.path === file.path) artifactStage.workspaceFile.value = file
}
function sharedFiles(item) {
  try { const meta = typeof item.item_metadata === 'string' ? JSON.parse(item.item_metadata) : item.item_metadata; return meta?.files || [] } catch { return [] }
}
function attachDroppedWorkspaceFile(payload) {
  if (!payload?.file || payload.profile !== getCurrentProfileId()) return
  if (String(payload.chatId) !== String(chatId.value)) {
    addToast('Attach this file from its original chat.', 'error')
    return
  }
  attachWorkspaceFile(payload.file)
}

async function attachWorkspaceFile(file: WorkspaceFile) {
  const draft = composerDraft.value
  try {
    const { data } = await axios.post(fileUrl(chatId.value, file, 'attach'), { path: file.path, entry: file.entry, media_id: file.media_id })
    draft.attachments.push({ filename: data.filename, workspace_ref: data })
  } catch { console.error('Unable to attach workspace file'); addToast('Unable to attach file', 'error') }
}
async function saveWorkspaceFile(file: WorkspaceFile) {
  try {
    await axios.post(fileUrl(chatId.value, file, 'save'), { path: file.path, entry: file.entry, media_id: file.media_id })
    addToast('Saved to library', 'success')
  } catch { addToast('Unable to save file', 'error') }
}
const loading = ref(true)
const loadError = ref(false)
const brokenMediaIds = ref(new Set<number>()) // Track media that failed to load (404/deleted)
const hasMore = ref(false)
// Keep draft reads inside ChatInputBox's render effect, away from history.
const { draft: composerDraft, text: messageInput, attachments: inputAttachments } = useChatDraft(chatId)
const mediaCollections = useChatMediaCollections({
  attachments: inputAttachments,
  canAttach: () => !noUsableChatModels.value,
  compare: (leftMediaId, rightMediaId) => enterCompare({ leftMediaId, rightMediaId }),
  panelAvailable: !narrow.value,
  panelItemId: artifactStage.collectionItemId,
  openPanel: artifactStage.openCollection,
  closePanel: artifactStage.closeCollection,
  projectId: () => (chat.value ? (chat.value.project_id ?? null) : undefined),
})
provide(CHAT_MEDIA_COLLECTIONS, mediaCollections)
watch(chatId, () => mediaCollections.selection.clear())
const { resolvedTheme } = useTheme()
const textRenderCache = createBoundedTextCache()
watch(chatId, () => textRenderCache.clear())
const itemIndex = computed(() => buildChatItemIndex(items.value))
// The queue and the sending flag belong to the chat, not this view: the same
// chat can be open full size and small in the dock at once.
const chatLiveScope = () => `${getApiBase()}|${getCurrentProfileId()}|${getCurrentDbGuid()}`
const liveState = useChatLiveState(chatId, chatLiveScope)
const sending = liveState.sending
const messageHistory = ref([])  // History of sent messages
const historyIndex = ref(-1)    // -1 = current input, 0+ = history position
const savedCurrentInput = ref('') // Saves current input when browsing history
const messagesContainer = ref(null)
const loadMoreSentinel = ref(null)
const loadMoreObserver = ref(null)
const chatInputBoxRef = ref(null)
const messageInputRef = computed(() => chatInputBoxRef.value?.textareaRef)
const textareaScrollRef = computed(() => chatInputBoxRef.value?.scrollWrapRef)
const agentRunning = ref(false)
const agentPlanning = ref(false)
const agentPaused = ref(false)
const runningNodes = ref([]) // Track currently running nodes: [{node_id, node_type, tool_name, display_name}]
const nodeStates = ref({}) // Track node execution states: { node_id: { status, display_name } }
// Work the agent started that runs on while the conversation continues,
// keyed by task id (see backend agent/v2/background.py).
const backgroundTasks = ref<Record<string, BackgroundTask>>({})
const runningBackgroundTasks = computed(() =>
  Object.values(backgroundTasks.value).filter(t => t.state === 'running'))
// Wake-ups the agent set for itself (backend agent/v2/timers.py).
const agentTimers = ref<AgentTimer[]>([])
// Non-zero while Stop asks whether to keep the turn's generations going.
const stopGeneratingCount = ref(0)
const suppressingPostStop = ref(false) // When true, ignore chat_item_created until agent responds to stop
const rawPlanItemIds = reactive(new Set()) // Track which plan items are in "raw" mode
const GENERIC_CHAT_ERROR_MESSAGE = 'Something went wrong.'
const LLM_SETUP_ERROR_TYPES = new Set([
  'llm_not_configured',
  'llm_not_logged_in',
  'llm_cloud_unreachable',
  'llm_local_missing',
  'llm_model_missing',
])
// Balance codes get their own dedicated card (see below), not the generic
// setup card. New codes plus legacy names still recognized as the same thing.
const INSUFFICIENT_BALANCE_ERROR_TYPES = new Set([
  'llm_insufficient_balance',
  'insufficient_balance',
  'llm_subscription_required',
  'subscription_required',
  'subscription_error',
])
const showDeleteModal = ref(false)
const showJobInfoModal = ref(false)
const showJobErrorModal = ref(false)
const showTraceModal = ref(false)
const selectedTraceId = ref(null)
const tracePlanId = ref(null)  // Filter traces by plan ID
const traceToolCallId = ref(null)  // Filter traces by tool_call_id (for delegate subagent traces)
const chatTraces = ref([])  // All traces for this chat
const selectedJob = ref(null)
const viewMode = ref('chat') // 'chat' or 'raw'
const _chatSettingsKey = makeProfileKey('chatSettingsPanelVisible')
const settingsPanelVisible = ref(localStorage.getItem(_chatSettingsKey) === 'true')
const focusedItemId = ref(null) // ID of item to focus in raw view
const debugMessages = ref(null) // Debug: what LLM sees
const debugSystemPrompt = ref(null) // The system prompt sent to agent
const debugAgentVersion = ref(null) // Agent version used for debug payload
const systemPromptExpanded = ref(false) // Toggle for system prompt display
const debugLoading = ref(false)
const llmUsage = ref(null) // Latest LLM usage stats from WebSocket
const generationProgress = ref(null) // { current: number, total: number } | null
const CHAT_AUTO_DELETE_DURATION = 'never'
const availableMarkers = ref([]) // Markers available for tagging
const mediaMarkers = ref({}) // Map of media_id -> array of markers
const selectedMediaIds = ref([]) // Media IDs selected for "that one" references
// inputDragging is now managed by ChatInputBox
const editingItemId = ref(null) // ID of item being edited, null if not editing
const editingText = ref('') // Current text in inline editor
const editingMinSize = ref({ width: 0, height: 0 }) // Original bubble size when editing started
const messageQueue = liveState.messageQueue // Server-persisted pending steers & queued follow-ups (shared per chat)
// Steers this view sent whose request hasn't answered yet, so the bubble shows
// the moment Enter is pressed. Dropped once the server's snapshot has them.
const optimisticSteers = ref<{ chatId: number | string; scope: string; item: QueuedMessage }[]>([])
// Everything heading into the conversation, shown as faded bubbles at the
// bottom of the transcript until the agent takes it in. Queued follow-ups from
// older clients show the same way, so nothing pending is ever invisible.
// Input ids already in the transcript: a late queue snapshot can still list
// one for a moment, and it must not show twice.
const deliveredInputIds = computed(() => {
  const ids = new Set<string>()
  for (const item of items.value) {
    if (item.item_type !== 'user_message' || !item.item_metadata) continue
    const meta = getItemMetadata(item)
    const id = meta?.steer_id || meta?.queued_input_id
    if (id) ids.add(id)
  }
  return ids
})
const pendingMessages = computed<QueuedMessage[]>(() => {
  const delivered = deliveredInputIds.value
  const server = messageQueue.value.filter(m => !delivered.has(m.id))
  const ids = new Set(server.map(m => m.id))
  const scope = chatLiveScope()
  const local = optimisticSteers.value
    .filter(o => o.chatId === chatId.value && o.scope === scope && !ids.has(o.item.id) && !delivered.has(o.item.id))
    .map(o => o.item)
  return local.length > 0 ? [...server, ...local] : server
})
// A new pending bubble comes into view the way a new message does.
watch(() => pendingMessages.value.map(m => m.id), (ids, previous) => {
  if (viewMode.value === 'raw' || !ids.some(id => !previous?.includes(id))) return
  nextTick(() => scrollToBottom())
})
const pendingStopAction = ref<null | { chatId: number | string; scope: string }>(null)
let stopLookupEpoch = 0
const hasRecalledSelectedMedia = computed(() => (composerDraft.value.recalledSelectedMediaIds?.length ?? 0) > 0)
// The agent's wake-ups and running work. It steps aside while the phone's
// keyboard is up: that space is the conversation's.
const activityDocked = computed(() =>
  (agentTimers.value.length > 0 || runningBackgroundTasks.value.length > 0)
  && !(isCompact.value && keyboardOpen.value))
// Any strip docked on top of the composer (it drops its top corners to match).
const agentsDocked = computed(() => agents.value.length > 0 && !(isCompact.value && keyboardOpen.value))
const composerDocked = computed(() => agentsDocked.value || activityDocked.value || mediaCollections.selection.selecting.value)
// uploadInput is now managed by ChatInputBox

// WebSocket - use shared singleton composable
const { on: onWsEvent, connected: wsConnected } = useWebSocket()
const wsUnsubscribes = [] // Store unsubscribe functions for cleanup
// Chat item detail is only sent for chats a client has open. Follows the
// same lifetime as the handlers below (mounted and active). A transcript read
// before the server confirmed the chat (slow acknowledgement) is reconciled
// once it does.
const chatTopic = useRealtimeTopic(() => (chatId.value ? `chat:${chatId.value}` : null), {
  onLateConfirm: () => {
    // A full load still in flight read before confirmation and would
    // overwrite (or block) a resync started now: reconcile after it lands.
    if (fullLoadsInFlight > 0) reconcileAfterLoad = chatId.value
    else resyncItems()
  },
})
let fullLoadsInFlight = 0
let reconcileAfterLoad = null

// Agent status computed
const agentStatus = computed(() => {
  if (agentPlanning.value) return 'planning'
  if (agentRunning.value) return 'generating'
  if (agentPaused.value) return 'paused'
  return 'idle'
})

const hasActiveHITLRequest = computed(() => (
  items.value.some(item => item.item_type === 'hitl_request' && isActiveHITLRequest(item))
))

const showAgentTypingIndicator = computed(() => (
  (agentRunning.value || agentPlanning.value) && !hasActiveHITLRequest.value && !hasRunningActivityGroup.value
))

const showStopButton = computed(() => (
  (agentRunning.value || agentPlanning.value) && !hasActiveHITLRequest.value
))

// True when the chat was interrupted by an app/server restart and is now idle:
// the most recent activity ended in a failed thinking step (zero-duration =
// cleanup-marked) or an orphaned tool_call with an "Interrupted by server
// restart" result, with no user_message after it. Hidden while the agent is
// active so it doesn't flash during normal turns.
const chatInterrupted = computed(() => {
  if (agentRunning.value || agentPlanning.value) return false
  if (hasActiveHITLRequest.value) return false
  for (let i = items.value.length - 1; i >= 0; i--) {
    const item = items.value[i]
    if (item.item_type === 'user_message') return false
    if (item.item_type === 'assistant_message' && isThinkingInterrupted(item)) return true
    if (item.item_type === 'tool_result') {
      const payload = typeof item.tool_result === 'string'
        ? (() => { try { return JSON.parse(item.tool_result) } catch { return null } })()
        : item.tool_result
      if (payload?.error && typeof payload.error === 'string'
          && payload.error.includes('Interrupted by server restart')) return true
    }
  }
  return false
})

// Remove null/undefined values from an object recursively
function stripNulls(obj) {
  if (Array.isArray(obj)) {
    return obj.map(stripNulls).filter(v => v !== null && v !== undefined)
  }
  if (obj !== null && typeof obj === 'object') {
    const result = {}
    for (const [key, value] of Object.entries(obj)) {
      if (value !== null && value !== undefined) {
        result[key] = stripNulls(value)
      }
    }
    return result
  }
  return obj
}

// Format node name for display in typing indicator (progressive form)
function formatNodeName(node) {
  let name
  // Prefer display_name_active for progress indicator (e.g., "Generating Images")
  if (node.display_name_active) {
    name = node.display_name_active
  } else if (node.display_name) {
    name = node.display_name
  } else if (node.tool_name) {
    name = node.tool_name.replace(/_/g, ' ')
  } else if (node.node_type) {
    name = node.node_type.replace(/_/g, ' ')
  } else {
    name = node.node_id
  }
  // Append progress if available (e.g., "Processing 9 Items (3/9)")
  if (node.current != null && node.total != null) {
    name += ` (${node.current}/${node.total})`
  }
  return name
}

// Get unique running node names (deduped by display_name_active)
const uniqueRunningNodeNames = computed(() => {
  const seen = new Set()
  const names = []
  for (const node of runningNodes.value) {
    const name = formatNodeName(node)
    if (!seen.has(name)) {
      seen.add(name)
      names.push(name)
    }
  }
  return names
})

// Format JSON with syntax highlighting
function formatJsonWithHighlighting(obj) {
  const cleaned = stripNulls(obj)
  const json = JSON.stringify(cleaned, null, 2)

  // Apply syntax highlighting via regex replacements
  return json
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    // Keys (before colon)
    .replace(/"([^"]+)":/g, '<span class="json-key">"$1"</span>:')
    // String values
    .replace(/: "([^"]*)"/g, ': <span class="json-string">"$1"</span>')
    // Numbers
    .replace(/: (-?\d+\.?\d*)/g, ': <span class="json-number">$1</span>')
    // Booleans
    .replace(/: (true|false)/g, ': <span class="json-boolean">$1</span>')
}

// HITL (Human-in-the-loop) helpers
const activeHITLNodeId = ref(null)

function parseHITLAction(item) {
  if (!item.item_metadata) return null
  try {
    return typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
  } catch (e) {
    console.error('Failed to parse HITL action:', e)
    return null
  }
}

const mediaDisplayParseCache = new WeakMap()

function parseMediaDisplayData(item) {
  if (!item?.item_metadata) return { rows: [], status: 'pending' }
  const raw = item.item_metadata
  const cached = mediaDisplayParseCache.get(item)
  if (cached && cached.raw === raw) return cached.data
  try {
    const metadata = typeof raw === 'string'
      ? JSON.parse(raw)
      : raw
    const data = metadata.display_data || { rows: [], status: 'pending' }
    mediaDisplayParseCache.set(item, { raw, data })
    return data
  } catch (e) {
    console.error('Failed to parse media display data:', e)
    return { rows: [], status: 'pending' }
  }
}

// A package is a deliverable you read, not a picture you zoom: opening one
// from a chat message lands on the artifact stage for its Asset — the same
// surface show(artifact=) opens — instead of the slideshow. Everything else
// keeps the slideshow. Embedded chats have no stage, so they keep it too.
async function openFromMediaDisplay(item, mediaId, slot) {
  if (!props.embedded) {
    const row = (parseMediaDisplayData(item).rows || []).find(r => r?.output?.media_id === mediaId)
    const output = row?.output
    if (output?.file_format && ['package', 'sheet', 'element'].includes(getMediaType({ file_format: output.file_format }))) {
      let assetId = output.asset_id
      if (!assetId) {
        // Older display rows predate asset_id on the row; the media itself knows.
        try {
          assetId = (await getMediaItem(mediaId, { includeTrashed: true }))?.asset_id
        } catch {
          assetId = null
        }
      }
      if (assetId) {
        await openArtifact(assetId)
        return
      }
    }
  }
  openSlideshow(mediaId, item.id, slot)
}

// Artifact chip collapse: only in standalone chats, and only once this chat's
// active artifact asset is known (composable loads it lazily on first sight).
// A contact sheet in the transcript: its card for the first version, a
// one-line update for every later one. Never a media panel.
function getSheetItem(item) {
  if (item?.item_type !== 'media_display') return null
  const meta = parseArtifactMeta(item)
  if (!meta) return null
  const rows = parseMediaDisplayData(item).rows || []
  const output = rows[0]?.output
  if (getMediaType({ file_format: output?.file_format || '' }) !== 'sheet') return null
  return { artifact: meta, mediaId: output.media_id }
}

// The newest update of each sheet shows as its card, so the sheet is always
// findable where the work is; earlier updates fold to one line each.
const latestSheetItemIds = computed(() => {
  const latestByAsset = new Map()
  for (const item of items.value) {
    const sheet = getSheetItem(item)
    if (sheet) latestByAsset.set(sheet.artifact.asset_id, item.id)
  }
  return new Set(latestByAsset.values())
})

// An element in the transcript, like a contact sheet: its card for the newest
// version, one quiet line for every earlier one. Never a media panel.
function getElementItem(item) {
  if (item?.item_type !== 'media_display') return null
  const meta = parseArtifactMeta(item)
  if (!meta) return null
  const output = (parseMediaDisplayData(item).rows || [])[0]?.output
  if (getMediaType({ file_format: output?.file_format || '' }) !== 'element') return null
  return { artifact: meta, mediaId: output.media_id }
}
const latestElementItemIds = computed(() => {
  const latestByAsset = new Map()
  for (const item of items.value) {
    const element = getElementItem(item)
    if (element) latestByAsset.set(element.artifact.asset_id, item.id)
  }
  return new Set(latestByAsset.values())
})
function openElementFromChat(element) {
  if (props.embedded) return
  selectArtifactChip(element.artifact)
}

function getSheetReview(item) {
  if (item?.item_type !== 'user_message' || !item.item_metadata) return null
  try {
    const metadata = typeof item.item_metadata === 'string' ? JSON.parse(item.item_metadata) : item.item_metadata
    return metadata?.contact_sheet_review || null
  } catch {
    return null
  }
}

function openSheetFromChat(sheetItem) {
  if (props.embedded) return
  openArtifact(sheetItem.artifact.asset_id, sheetItem.artifact.revision_id)
}

// The artifact stage needs room. Small in the dock, opening an artifact (or a
// shared file) takes the chat full size, open at that artifact.
function openArtifact(assetId, revisionId = null) {
  if (props.docked || props.agentPanel) return expandToFull({ kind: 'asset', assetId, revisionId })
  return artifactStage.openOnAsset(assetId, revisionId)
}
// The slideshow over this chat edits a video in this chat's own panel.
provideVideoEditHost({
  chatId: () => (narrow.value ? null : (chatId.value == null ? null : Number(chatId.value))),
  show: (assetId) => {
    if (narrow.value) return false
    if (slideshowState.active) closeSlideshow()
    void artifactStage.openOnAsset(assetId)
    return true
  },
}, async () => {
  const ids = [...new Set(liveChatMediaIds.value.map(Number))].reverse().slice(0, 300)
  const found = await getMediaItemsBatch(ids, { includeTrashed: false })
  return ids.map(id => found.get(id)).filter(Boolean)
})
function selectArtifactChip(artifact) {
  if (props.docked || props.agentPanel) return expandToFull({ kind: 'asset', assetId: artifact.asset_id, revisionId: artifact.revision_id })
  artifactStage.selectFromChip(artifact)
}
function previewWorkspaceFile(file) {
  if (props.docked || props.agentPanel) return expandToFull({ kind: 'file', file })
  artifactStage.openFile(file)
}
// Open small: dock this chat, open, and go back to where you were. Its tab in
// the sidebar is untouched.
function openSmall() {
  if (chatId.value == null) return
  chatDock.open(chatId.value, { front: true })
  if (window.history.state?.back) router.back()
  else router.push({ name: 'browse' })
}
function expandToFull(intent = null) {
  if (chatId.value == null) return
  if (intent) setStageIntent(chatId.value, intent)
  router.push({ name: 'chat', params: { id: chatId.value } })
}
// Opened full size from the dock at an artifact: show it.
function applyStageIntent() {
  if (props.docked || props.agentPanel || chatId.value == null) return
  const intent = takeStageIntent(chatId.value)
  if (!intent) return
  if (intent.kind === 'file') artifactStage.openFile(intent.file)
  else artifactStage.openOnAsset(intent.assetId, intent.revisionId)
}

function isUserArtifactItem(item) {
  return parseArtifactMeta(item)?.by === 'user'
}

function getStagedItemArtifact(item) {
  if (props.embedded || artifactStage.assetId.value == null) return null
  const meta = parseArtifactMeta(item)
  if (!meta || meta.asset_id !== artifactStage.assetId.value) return null
  return meta
}

function parseProgressDisplayData(item) {
  const fallback = { title: null, status: 'in_progress', current: 0, total: 0, previews: [] }
  if (!item.item_metadata) return fallback
  try {
    const metadata = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return metadata.display_data || fallback
  } catch (e) {
    console.error('Failed to parse progress display data:', e)
    return fallback
  }
}

function parseScoredResultsData(item) {
  if (!item.item_metadata) return { criteria: '', items: [] }
  try {
    const metadata = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return metadata.scored_data || { criteria: '', items: [] }
  } catch (e) {
    console.error('Failed to parse scored results data:', e)
    return { criteria: '', items: [] }
  }
}

function parseGridGenerationData(item) {
  if (!item.item_metadata) return { cells: [], status: 'pending', rows: 0, cols: 0 }
  try {
    const metadata = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return metadata.display_data || { cells: [], status: 'pending', rows: 0, cols: 0 }
  } catch (e) {
    console.error('Failed to parse grid generation data:', e)
    return { cells: [], status: 'pending', rows: 0, cols: 0 }
  }
}

function parseAnalysisData(item) {
  if (!item.item_metadata) return { description: 'No analysis data' }
  try {
    const metadata = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return metadata.analysis_data || { description: 'No analysis data' }
  } catch (e) {
    console.error('Failed to parse analysis data:', e)
    return { description: 'Failed to load analysis' }
  }
}

function isActiveHITLRequest(item) {
  const action = parseHITLAction(item)
  if (!action || action.closed) return false // closed: its code stopped while it waited
  if (!items.value.some(i => i.id === item.id)) return false
  return !findHitlResponseItem(items.value, item)
}

function shouldShowHITLRequest(item) {
  const action = parseHITLAction(item)
  if (!action) return false
  // Hide completed v1 tool permission requests (result captured in response)
  if (action.type === 'request_tool_permission' && !isActiveHITLRequest(item)) {
    return false
  }
  // Always show v2_tool_permission (both active and completed)
  // Always show plan_approval (both active and completed)
  return true
}

function findHITLResponse(requestItem) {
  if (parseHITLAction(requestItem)?.closed) return { approved: false, interrupted: true }
  return hitlResponseData(findHitlResponseItem(items.value, requestItem))
}

function getToolCallErrorMessage(toolCallItem) {
  const result = findToolResult(toolCallItem)
  if (!result?.tool_result) return ''
  const payload = typeof result.tool_result === 'string' ? (() => { try { return JSON.parse(result.tool_result) } catch { return result.tool_result } })() : result.tool_result
  if (typeof payload === 'object') return payload.description || payload.error || ''
  return String(payload)
}

function isToolResultInActivityGroup(toolResultItem) {
  // Check if this tool_result's parent tool_call is inside an activity group
  const toolCallId = toolResultItem.tool_call_id
  if (!toolCallId) return false
  const parentToolCall = itemIndex.value.firstToolCalls.get(toolCallId)
  if (!parentToolCall) return false
  return !!activityGroupInfo.value.get(parentToolCall.id)
}

function findToolResult(toolCallItem) {
  return itemIndex.value.toolResults.get(toolCallItem.id) || null
}

function getToolCallResultData(toolCallItem) {
  const result = findToolResult(toolCallItem)
  if (!result) return null
  const payload = result.tool_result
  if (!payload) return null
  if (typeof payload === 'object') return payload
  try {
    return JSON.parse(payload)
  } catch {
    return payload
  }
}

function getToolCallStatus(toolCallItem) {
  const resultData = getToolCallResultData(toolCallItem)
  if (!resultData) return 'running'
  if (typeof resultData === 'object' && resultData?.error) return 'failed'
  return 'completed'
}

function getToolCallStatusLabel(toolCallItem) {
  const status = getToolCallStatus(toolCallItem)
  if (status === 'failed') return 'Failed'
  return 'Running'
}

// Friendly display names for agent tools (avoid developer jargon)
const TOOL_DISPLAY_NAMES = {
  call_tool: null,       // Special: uses tool_args._display_name or tool_id
  run_code: 'Working…',  // Special: uses tool_args._display_name (agent-supplied label)
  bash: 'Running command',
  ask_user: 'Asking you',
  browse_web: 'Browsing web',
  library: null,         // Special: varies by action arg
  element: null,         // Special: varies by action arg
  skill: null,           // Special: "Skill: <display_name>"
  stimpack: null,        // backward compat for old chats: "Skill: <display_name>"
  delegate: null,        // Special: shows specialist or truncated task
  agent_capabilities: 'Checking available models',
  delegate_task: 'Starting agent',
  task_status: 'Checking agent progress',
  task_cancel: 'Stopping agent',
  chat_list: 'Finding chats',
  chat_read: 'Reading chat',
  chat_send: 'Sending a message',
  chat_wait: 'Waiting for a reply',
  chat_launch: 'Starting chat',
  chat_transfer: 'Sharing chat context',
  glob: 'Finding files',
  grep: 'Searching files',
  read_file: 'Reading file',
  write_file: 'Saving file',
  edit_file: 'Editing file',
  create_parameter_sweep: 'Creating parameter sweep',
  assemble_grid: 'Creating grid',  // backward compat for old chats
  assemble_set: 'Creating set',
  create_layout: 'Creating layout',
  render_html: 'Rendering layout',  // backward compat for old chats
  analyze_flow: 'Analyzing flow',
  flow_inspect: 'Analyzing flow',  // backward compat: renamed from flow_inspect
  flow_update: 'Updating flow',
}

// Library action → display copy
const LIBRARY_ACTION_NAMES = {
  search: 'Searching library',
  browse: 'Browsing library',
  browse_schema: 'Browsing library',
  browse_options: 'Browsing library',
  get: 'Looking up asset',
  save: 'Saving to library',
  lineage: 'Checking lineage',
  tag: 'Tagging',
  marker: 'Marking',
  collection: 'Organizing collection',
}

// Element action → display copy
const ELEMENT_ACTION_NAMES = {
  list: 'Looking up elements',
  open: 'Opening element',
  init: 'Starting element',
  save: 'Saving element',
}

// Infrastructure tools hidden from pill summary (still shown in expanded timeline)
const HIDDEN_TOOLS = new Set(['list_tools', 'get_schema', 'discover', 'view_image', 'notepad', 'sdk_help', 'show'])

// All known display names (for pill and expanded timeline)
const ALL_TOOL_DISPLAY_NAMES = {
  ...Object.fromEntries(Object.entries(TOOL_DISPLAY_NAMES).filter(([, v]) => v !== null)),
  // Hidden tools get friendly names in expanded timeline
  list_tools: 'Exploring tools',
  get_schema: 'Exploring tools',
  discover: 'Exploring tools',
  view_image: 'Viewing image',
  notepad: 'Taking notes',
  sdk_help: 'Reading docs',
  show: 'Showing work',
  share_files: 'Show files',
}

function formatToolCallName(name) {
  if (!name) return 'Tool'
  if (ALL_TOOL_DISPLAY_NAMES[name]) return ALL_TOOL_DISPLAY_NAMES[name]
  const acronyms = { html: 'HTML', css: 'CSS', url: 'URL', api: 'API', json: 'JSON', id: 'ID', stp: 'STP' }
  return name.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase())
    .replace(/\b\w+\b/g, w => acronyms[w.toLowerCase()] || w)
}

// Format a raw tool_id like "comfyui:flux-klein-9b" into "Flux Klein 9B"
function formatToolId(toolId) {
  // Strip provider prefix (e.g. "comfyui:" or "a1111:")
  const name = toolId.includes(':') ? toolId.split(':').slice(1).join(':') : toolId
  return name.replace(/[-_]/g, ' ').replace(/\b\w/g, c => c.toUpperCase())
}

// Get display name for a tool_call item (uses tool_args for call_tool)
function getToolCallDisplayName(toolCallItem) {
  const args = toolCallItem.tool_args || {}

  if (toolCallItem.tool_name === 'call_tool') {
    if (args._display_name) return String(args._display_name)
    const toolId = args.tool_id
    if (toolId) return formatToolId(String(toolId))
    return 'Tool'
  }
  if (toolCallItem.tool_name === 'run_code') {
    // Agent supplies a present-progressive label ("Generating image"); fall back to a
    // neutral verb rather than exposing the "Running Script" implementation detail.
    if (args._display_name) return String(args._display_name)
    return 'Working…'
  }
  if (toolCallItem.tool_name === 'skill' || toolCallItem.tool_name === 'stimpack') {
    // Fallback shows only the leaf of a pack-qualified name ("pack/skill")
    const leaf = args.name ? String(args.name).split('/').pop() : null
    const displayName = args._display_name || (leaf ? formatToolId(leaf) : null)
    return displayName ? `Skill: ${displayName}` : 'Skill'
  }
  if (toolCallItem.tool_name === 'mcp') {
    return args.action === 'call' && args.tool ? `${args.tool} · ${args.server || 'MCP'}` : 'Looking up tools'
  }
  if (toolCallItem.tool_name === 'delegate_task' && args.title) return `Delegating · ${args.title}`
  if (toolCallItem.tool_name === 'delegate') {
    if (args.specialist) return formatToolId(String(args.specialist))
    const task = String(args.task || '').trim()
    if (task) {
      const short = task.length > 40 ? task.slice(0, 40) + '…' : task
      return `Delegating: ${short}`
    }
    return 'Delegating Task'
  }
  if (toolCallItem.tool_name === 'library') {
    const action = (args.action || '').toLowerCase().trim()
    return LIBRARY_ACTION_NAMES[action] || 'Library'
  }
  if (toolCallItem.tool_name === 'element') {
    const action = (args.action || '').toLowerCase().trim()
    return ELEMENT_ACTION_NAMES[action] || 'Element'
  }
  return formatToolCallName(toolCallItem.tool_name)
}

function getToolCallPreview(toolCallItem) {
  const args = toolCallItem.tool_args || {}
  switch (toolCallItem.tool_name) {
    case 'run_code':
      return String(args.code || '').trim().split('\n')[0] || 'Running Python code'
    case 'bash':
      return String(args.command || '').trim() || 'Running shell command'
    case 'browse_web':
      if (args.action === 'fetch') return String(args.url || '').trim() || 'Fetching URL'
      return String(args.query || '').trim() || 'Searching the web'
    case 'ask_user':
      return String(args.question || '').trim() || 'Waiting for user input'
    case 'show':
      return ''
    case 'call_tool': {
      // Show task type or prompt snippet instead of raw tool_id
      const taskType = args._task_type || args.inputs?._task_type
      if (taskType) return formatTaskTypeLabel(String(taskType))
      const prompt = args.inputs?.prompt || args.inputs?.positive_prompt
      if (prompt) return String(prompt).slice(0, 60)
      return ''
    }
    default:
      return ''
  }
}

function getToolCallDetails(toolCallItem) {
  const args = toolCallItem.tool_args || {}
  if (toolCallItem.tool_name === 'run_code') return String(args.code || '').trim()
  if (toolCallItem.tool_name === 'bash') return String(args.command || '').trim()
  if (toolCallItem.tool_name === 'browse_web') {
    if (args.action === 'fetch') return String(args.url || '').trim()
    return String(args.query || '').trim()
  }
  if (toolCallItem.tool_name === 'ask_user') return String(args.question || '').trim()
  if (toolCallItem.tool_name === 'create_layout' || toolCallItem.tool_name === 'render_html') {
    let detail = String(args.html || '').trim()
    if (args.css) detail += '\n\n/* --- CSS --- */\n' + String(args.css).trim()
    return detail
  }
  try {
    const text = JSON.stringify(args, null, 2)
    return text === '{}' ? '' : text
  } catch {
    return ''
  }
}

function getToolCallDetailKind(toolCallItem) {
  if (toolCallItem.tool_name === 'run_code' || toolCallItem.tool_name === 'bash' || toolCallItem.tool_name === 'create_layout' || toolCallItem.tool_name === 'render_html') return 'code'
  const details = getToolCallDetails(toolCallItem)
  if (details && details.startsWith('{')) return 'json'
  return 'text'
}

function getToolCallLanguage(toolCallItem) {
  if (toolCallItem.tool_name === 'run_code') return 'python'
  if (toolCallItem.tool_name === 'bash') return 'bash'
  if (toolCallItem.tool_name === 'create_layout' || toolCallItem.tool_name === 'render_html') return 'html'
  return 'text'
}

function formatToolCallJson(toolCallItem) {
  const details = getToolCallDetails(toolCallItem)
  try {
    const parsed = JSON.parse(details)
    return formatJsonWithHighlighting({ tool_args: parsed })
  } catch {
    return escapeHtml(details)
  }
}

function formatToolResultJson(toolCallItem) {
  const resultData = getToolCallResultData(toolCallItem)
  if (!resultData) return ''
  try {
    return formatJsonWithHighlighting({ tool_result: resultData })
  } catch {
    return escapeHtml(String(resultData))
  }
}

// ─── Activity Group System ───
// Groups consecutive thinking + tool call items into collapsible activity blocks

const expandedActivityGroups = ref(new Set())
const expandedDelegates = ref(new Set())  // Track which delegate details the user has expanded/collapsed
const autoExpandedDelegates = new Set()   // Track which delegates we've auto-expanded (not reactive, just bookkeeping)

function isVisibleActivityItem(item) {
  // Thinking-only assistant messages
  if (item.item_type === 'assistant_message' && hasThinking(item) && !getDisplayText(item)) return true
  // Tool calls
  if (item.item_type === 'tool_call') return true
  return false
}

function isInvisiblePassthroughItem(item) {
  // Items that are already hidden in the UI and shouldn't break activity groups
  if (item.item_type === 'tool_result') return true
  if (item.item_type === 'assistant_message' && !hasThinking(item) && !getDisplayText(item)) return true
  if (item.item_type === 'hitl_response') return true
  if (item.item_type === 'hitl_request' && !shouldShowHITLRequest(item)) return true
  // Output items rendered elsewhere but shouldn't break tool call grouping
  if (item.item_type === 'media_display' || item.item_type === 'file_display') return true
  if (item.item_type === 'progress_display') return true
  if (item.item_type === 'generated_media') return true
  if (item.item_type === 'grid_generation') return true
  if (item.item_type === 'scored_results') return true
  if (item.item_type === 'notepad_display') return true
  if (item.item_type === 'stimpack_injection') return true
  return false
}

// Filter out child items (subagent activity) from the main list
const topLevelItems = computed(() => {
  return items.value.filter(item => !item.parent_item_id)
})

// Subagent steps whose delegate call is not loaded: a window that starts in
// the middle of an enormous delegation (see the partial-turn row).
const orphanSubagentSteps = computed(() => {
  const byId = itemIndex.value.byId
  let count = 0
  for (const item of items.value) {
    if (item.parent_item_id && !byId.has(item.parent_item_id) && item.item_type === 'tool_call') count++
  }
  return count
})

// Skills menu on the chat input — the one place skills are seen/activated.
// Regular chats list chat-eligible skills; embedded (flow) chats list
// flow-eligible ones. Activation state comes from stimpack_injection items
// (legacy items carry stimpack_* metadata keys). The loaded window may not
// reach the turn that invoked a skill, so the server also reports every
// skill invoked in the chat.
const serverInvokedSkills = ref({ chatId: null, names: [] })
const invokedSkillKeySet = computed(() => {
  const keys = new Set()
  if (serverInvokedSkills.value.chatId === chatId.value) {
    for (const name of serverInvokedSkills.value.names) keys.add(name)
  }
  for (const item of items.value) {
    if (item.item_type !== 'stimpack_injection') continue
    const meta = item.item_metadata || {}
    const name = meta.skill_name || meta.stimpack_name
    if (name) keys.add(name)
  }
  return keys
})

const eligibleSkills = ref([])
const invokingSkillName = ref(null)

async function loadEligibleSkills() {
  try {
    const all = await listSkillsApi()
    const env = props.embedded ? 'flow' : 'chat'
    eligibleSkills.value = all.filter(s => s.environments?.[env])
  } catch (err) {
    console.error('Failed to load skills:', err)
  }
}

async function activateSkill(name) {
  invokingSkillName.value = name
  try {
    // The resulting stimpack_injection item arrives via WebSocket and flips
    // the status dot through invokedSkillKeySet.
    const response = await fetch(`/api/chats/${chatId.value}/invoke-skill`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    })
    if (!response.ok) throw new Error(await response.text())
  } catch (err) {
    reportActionError("Couldn't activate skill.", err)
  } finally {
    invokingSkillName.value = null
  }
}

function handleSkillsChanged() {
  loadEligibleSkills()
}

// Get child items for a given parent (delegate tool_call)
function getChildItems(parentItemId) {
  return itemIndex.value.children.get(parentItemId) || []
}

// Get visible activity items for a delegate's nested timeline
const delegateActivityItems = computed(() => {
  const byParent = new Map()
  for (const [parentId, children] of itemIndex.value.children) {
    byParent.set(parentId, children.filter(item =>
      item.item_type === 'tool_call' || (item.item_type === 'assistant_message' && hasThinking(item))
    ))
  }
  return byParent
})
function getDelegateActivityItems(parentItemId) {
  return delegateActivityItems.value.get(parentItemId) || []
}

// Get delegate nested activity summary (mirrors getActivityGroupSummaryRaw)
const delegateSummaries = computed(() => {
  const summaries = new Map()
  for (const parentId of itemIndex.value.children.keys()) {
    summaries.set(parentId, computeDelegateActivitySummary(parentId))
  }
  return summaries
})
const EMPTY_DELEGATE_SUMMARY = { toolNames: [], isRunning: false, hasRunningThinking: false }
function getDelegateActivitySummary(parentItemId) {
  return delegateSummaries.value.get(parentItemId) || EMPTY_DELEGATE_SUMMARY
}

function computeDelegateActivitySummary(parentItemId) {
  const children = getChildItems(parentItemId)
  const toolNames = []
  let hasRunningTool = false
  let hasRunningThinking = false

  for (const item of children) {
    if (item.item_type === 'tool_call') {
      if (getDelegateChildToolStatus(item) === 'running') hasRunningTool = true
      if (HIDDEN_TOOLS.has(item.tool_name)) continue
      const displayName = getToolCallDisplayName(item)
      if (toolNames.length === 0 || toolNames[toolNames.length - 1] !== displayName) {
        toolNames.push(displayName)
      }
    }
    if (item.item_type === 'assistant_message' && hasThinking(item)) {
      if (isThinkingInProgress(item)) {
        hasRunningThinking = true
      }
    }
  }

  const isRunning = hasRunningTool || hasRunningThinking
  return { toolNames, isRunning, hasRunningThinking }
}

// Find tool result among child items (not main items list)
function getDelegateChildToolStatus(toolCallItem) {
  const result = itemIndex.value.childResults.get(toolCallItem.parent_item_id)?.get(toolCallItem.tool_call_id)
  if (!result) return 'running'
  const payload = result.tool_result
  if (!payload) return 'running'
  let parsed = payload
  if (typeof payload === 'string') {
    try { parsed = JSON.parse(payload) } catch { return 'completed' }
  }
  if (typeof parsed === 'object' && parsed?.error) return 'failed'
  return 'completed'
}

// Get details (args) for a delegate child tool call — reuse the same logic as parent
function getDelegateChildToolDetails(toolCallItem) {
  return getToolCallDetails(toolCallItem)
}

// Get error message for a failed delegate child tool call
function getDelegateChildToolError(toolCallItem) {
  const result = itemIndex.value.childResults.get(toolCallItem.parent_item_id)?.get(toolCallItem.tool_call_id)
  if (!result?.tool_result) return ''
  const payload = typeof result.tool_result === 'string'
    ? (() => { try { return JSON.parse(result.tool_result) } catch { return result.tool_result } })()
    : result.tool_result
  if (typeof payload === 'object') return payload.description || payload.error || ''
  return String(payload)
}

const activityGroupInfo = computed(() => {
  const map = new Map()
  let currentGroup = null

  for (const item of topLevelItems.value) {
    if (isVisibleActivityItem(item)) {
      if (!currentGroup) {
        currentGroup = { id: `ag-${item.id}`, items: [], firstId: item.id }
      }
      currentGroup.items.push(item)
      map.set(item.id, currentGroup)
    } else if (isInvisiblePassthroughItem(item) && currentGroup) {
      // Skip over invisible items without breaking the group
      continue
    } else {
      currentGroup = null
    }
  }

  return map
})

// Skill links name the skill, not its folder: look up each new folder once,
// and again after skills change.
const skillNames = ref({})
const skillNamesAsked = new Set()
const skillWritesSeen = new Set()
let skillNamesTicket = 0
function skillName(folder) {
  if (!(folder in skillNames.value) && !skillNamesAsked.has(folder)) {
    skillNamesAsked.add(folder)
    const ticket = ++skillNamesTicket
    axios.get(getApiBase() + '/skills').then(({ data }) => {
      if (ticket !== skillNamesTicket) return
      skillNames.value = Object.fromEntries(data.filter(s => s.files_path).map(s => [s.files_path, s.name]))
    }).catch(() => { skillNamesAsked.delete(folder) })
  }
  return skillNames.value[folder] || folder.split('/').pop()
}
function forgetSkillNames() {
  skillNames.value = {}
  skillNamesAsked.clear()
}
window.addEventListener('stimpacks-changed', forgetSkillNames)
onUnmounted(() => window.removeEventListener('stimpacks-changed', forgetSkillNames))

function launchedChats(group) {
  return group.items
    .filter(item => item.tool_name === 'chat_launch' || (item.tool_name === 'chat_transfer' && item.tool_args?.action === 'fork'))
    .map(getToolCallResultData)
    .filter(result => Number.isInteger(result?.chat_id))
}

function writtenSkills(group) {
  const folders = new Set<string>()
  for (const item of group.items) {
    if (!['write_file', 'edit_file'].includes(item.tool_name) || getToolCallStatus(item) !== 'completed') continue
    const path = item.tool_args?.file_path
    if (typeof path !== 'string') continue
    const match = path.match(/^(?:\.\/)?skills\/([^/]+(?:\/skills\/[^/]+)?)\/SKILL\.md$/)
    if (match) folders.add(match[1])
    // A newly finished write may have renamed the skill.
    if (match && !skillWritesSeen.has(item.id)) {
      skillWritesSeen.add(item.id)
      skillNamesAsked.delete(match[1])
      if (match[1] in skillNames.value) skillNames.value = Object.fromEntries(Object.entries(skillNames.value).filter(([k]) => k !== match[1]))
    }
  }
  return [...folders]
}

function getActivityGroup(itemId) {
  return activityGroupInfo.value.get(itemId)
}

// Filter out activity items that would render as blank (e.g. thinking with no content and not in progress)
const visibleActivityItems = computed(() => {
  const byGroup = new Map()
  for (const group of activityGroupInfo.value.values()) {
    if (byGroup.has(group.id)) continue
    byGroup.set(group.id, group.items.filter(item => {
      if (item.item_type === 'tool_call') return true
      return item.item_type === 'assistant_message' && hasThinking(item)
        && (!!getThinkingContent(item) || isThinkingInProgress(item))
    }))
  }
  return byGroup
})
function getVisibleActivityItems(group) {
  return visibleActivityItems.value.get(group.id) || []
}

function isFirstInActivityGroup(itemId) {
  const group = activityGroupInfo.value.get(itemId)
  return group && group.firstId === itemId
}

// The oldest loaded activity group, when older history may hold more of its
// steps (a window split an enormous turn). Passthrough items such as tool
// results do not end a group, so they are skipped to find it.
const partialActivityGroupId = computed(() => {
  if (!hasMore.value) return null
  for (const item of topLevelItems.value) {
    const group = activityGroupInfo.value.get(item.id)
    if (group) return group.id
    if (!isInvisiblePassthroughItem(item)) return null
  }
  return null
})

// A group is named after its first loaded item. When a page boundary split
// it, the older page that completes it renames it, so expansion recorded
// under any member's name still applies.
const expandedGroupIds = computed(() => {
  const open = new Set()
  if (!expandedActivityGroups.value.size) return open
  for (const [itemId, group] of activityGroupInfo.value) {
    if (expandedActivityGroups.value.has(`ag-${itemId}`)) open.add(group.id)
  }
  return open
})

function toggleActivityGroup(groupId) {
  const s = new Set(expandedActivityGroups.value)
  if (expandedGroupIds.value.has(groupId)) {
    const group = activityGroupInfo.value.get(Number(groupId.slice(3)))
    s.delete(groupId)
    for (const item of group?.items || []) s.delete(`ag-${item.id}`)
  } else {
    s.add(groupId)
  }
  expandedActivityGroups.value = s
}

function isActivityGroupExpanded(groupId) {
  return expandedGroupIds.value.has(groupId)
}

function toolCallHasExpandableContent(actItem) {
  if (getToolCallStatus(actItem) === 'failed') return true
  if (!getToolCallDetails(actItem)) return false
  const kind = getToolCallDetailKind(actItem)
  if (kind === 'json') return devModeRef.value
  return true // code or text
}

// Delegate expand/collapse: auto-expand running delegates once, then let user control
function isDelegateExpanded(itemId) {
  return expandedDelegates.value.has(itemId)
}

function onDelegateToggle(itemId, event) {
  const isOpen = event.target.open
  const s = new Set(expandedDelegates.value)
  if (isOpen) s.add(itemId)
  else s.delete(itemId)
  expandedDelegates.value = s
}

// Auto-expand delegates when they first appear as running
function autoExpandRunningDelegates() {
  let changed = false
  const s = new Set(expandedDelegates.value)
  for (const item of items.value) {
    if (item.item_type === 'tool_call' && item.tool_name === 'delegate' && !autoExpandedDelegates.has(item.id)) {
      const summary = getDelegateActivitySummary(item.id)
      if (summary.isRunning || getChildItems(item.id).length > 0) {
        autoExpandedDelegates.add(item.id)
        s.add(item.id)
        changed = true
      }
    }
  }
  if (changed) expandedDelegates.value = s
}
watch(() => items.value.length, autoExpandRunningDelegates)

// Check if this is the last activity group (failures in non-last groups were self-healed)
const lastActivityGroup = computed(() => {
  let lastSeen = null
  const seen = new Set()
  for (const g of activityGroupInfo.value.values()) {
    if (!seen.has(g.id)) {
      seen.add(g.id)
      lastSeen = g
    }
  }
  return lastSeen
})
function isLastActivityGroup(group) {
  return lastActivityGroup.value?.id === group.id
}

// Track assistant messages whose thinking is absorbed by a preceding activity group
const itemsFollowingActivityGroup = computed(() => {
  const result = new Map() // itemId -> group
  let lastGroup = null

  for (const item of topLevelItems.value) {
    if (activityGroupInfo.value.has(item.id)) {
      lastGroup = activityGroupInfo.value.get(item.id)
    } else if (item.item_type === 'user_message') {
      // User messages break the chain entirely
      lastGroup = null
    } else if (item.item_type === 'assistant_message' && hasThinking(item)) {
      // Assistant message with thinking following an activity group — absorb the thinking
      if (lastGroup) {
        result.set(item.id, lastGroup)
      }
      lastGroup = null
    }
    // Other item types (media_display, progress_display, tool_result, etc.)
    // are output from the activity group and don't break the chain
  }

  return result
})

// Check if any activity group is currently running (to suppress typing indicator)
const hasRunningActivityGroup = computed(() => {
  const seen = new Set()
  for (const group of activityGroupInfo.value.values()) {
    if (seen.has(group.id)) continue
    seen.add(group.id)
    if (getActivityGroupSummaryRaw(group).isRunning) return true
  }
  return false
})

// Core summary logic (without trailing thinking)
function getActivityGroupSummaryRaw(group) {
  const toolNames = []
  let totalThinkingSeconds = 0
  let hasRunningTool = false
  let hasRunningThinking = false

  for (const item of group.items) {
    if (item.item_type === 'tool_call') {
      if (getToolCallStatus(item) === 'running') hasRunningTool = true
      // Skip infrastructure tools from pill summary
      if (HIDDEN_TOOLS.has(item.tool_name)) continue
      const displayName = getToolCallDisplayName(item)
      // Deduplicate consecutive identical names
      if (toolNames.length === 0 || toolNames[toolNames.length - 1] !== displayName) {
        toolNames.push(displayName)
      }
    }
    if (item.item_type === 'assistant_message' && hasThinking(item)) {
      if (isThinkingInProgress(item)) {
        hasRunningThinking = true
      } else {
        const meta = getItemMetadata(item)
        if (meta?.thinking_duration_seconds) totalThinkingSeconds += meta.thinking_duration_seconds
      }
    }
  }

  const isRunning = hasRunningTool || hasRunningThinking
  const toolCalls = group.items.filter(i => i.item_type === 'tool_call')
  const lastToolCall = toolCalls[toolCalls.length - 1]
  const hasFailed = lastToolCall ? getToolCallStatus(lastToolCall) === 'failed' : false

  return { toolNames, totalThinkingSeconds, isRunning, hasFailed, hasRunningTool, hasRunningThinking }
}

// Pre-index absorbed thinking rather than scanning every group's followers
// again for each pill. Summaries are shared by the template and status header.
const thinkingItemsByGroup = computed(() => {
  const byGroup = new Map()
  for (const [itemId, group] of itemsFollowingActivityGroup.value) {
    let following = byGroup.get(group.id)
    if (!following) byGroup.set(group.id, following = [])
    const item = itemIndex.value.byId.get(itemId)
    if (item) following.push(item)
  }
  return byGroup
})
const activitySummaries = computed(() => {
  const summaries = new Map()
  for (const group of activityGroupInfo.value.values()) {
    if (!summaries.has(group.id)) summaries.set(group.id, computeActivityGroupSummary(group))
  }
  return summaries
})
function getActivityGroupSummary(group) {
  return activitySummaries.value.get(group.id)
}

function computeActivityGroupSummary(group) {
  const raw = getActivityGroupSummaryRaw(group)
  let { toolNames, totalThinkingSeconds, isRunning, hasFailed, hasRunningThinking } = raw

  // Include trailing thinking from assistant messages that follow this group
  for (const item of thinkingItemsByGroup.value.get(group.id) || []) {
    if (isThinkingInProgress(item)) {
      hasRunningThinking = true
      isRunning = true
    } else {
      const meta = getItemMetadata(item)
      if (meta?.thinking_duration_seconds) totalThinkingSeconds += meta.thinking_duration_seconds
    }
  }

  let thinkingLabel = ''
  if (hasRunningThinking) {
    thinkingLabel = 'thinking'
  } else if (totalThinkingSeconds > 0) {
    if (totalThinkingSeconds < 60) {
      thinkingLabel = `${totalThinkingSeconds.toFixed(1)}s`
    } else {
      const mins = Math.floor(totalThinkingSeconds / 60)
      const secs = (totalThinkingSeconds % 60).toFixed(0)
      thinkingLabel = `${mins}m ${secs}s`
    }
  }

  return { toolNames, thinkingLabel, isRunning, hasFailed, hasRunningThinking }
}

function getHITLSummary(item) {
  const action = parseHITLAction(item)
  if (!action) return 'HITL request'
  const typeLabels = {
    'approve': 'Approval requested',
    'choose': 'Choice requested',
    'feedback': 'Feedback requested',
    'answer': 'Question asked'
  }
  return typeLabels[action.type] || 'HITL request'
}

function getHITLResponseSummary(item) {
  if (!item.item_metadata) return 'Response submitted'
  try {
    const data = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    const response = data.response || {}
    const actionType = data.action_type

    if (actionType === 'approve') {
      return response.approved ? 'Approved' : 'Rejected'
    }
    if (actionType === 'choose') {
      const count = response.selected_media_ids?.length || 0
      return `Selected ${count} image${count !== 1 ? 's' : ''}`
    }
    if (actionType === 'feedback') {
      const fb = response.item_feedback || {}
      const liked = Object.values(fb).filter(v => v === true).length
      const disliked = Object.values(fb).filter(v => v === false).length
      return `${liked} liked, ${disliked} disliked`
    }
    if (actionType === 'answer') {
      return response.answer || 'Response submitted'
    }
    return 'Response submitted'
  } catch (e) {
    return 'Response submitted'
  }
}

function handleHITLResponded() {
  activeHITLNodeId.value = null
}

async function handleCompareFromSlideshow({ leftMediaId, rightMediaId }) {
  await enterCompare({ leftMediaId, rightMediaId, returnTo: 'slideshow' })
}

// Plan visualization helpers
function hasPlanData(item) {
  if (!item.item_metadata) return false
  try {
    const data = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return data && data.nodes && Array.isArray(data.nodes)
  } catch (e) {
    return false
  }
}

function getPlanData(item) {
  if (!item.item_metadata) return { nodes: [] }
  try {
    const data = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return data || { nodes: [] }
  } catch (e) {
    return { nodes: [] }
  }
}

// Notepad helpers
function hasNotepadData(item) {
  if (!item.item_metadata) return false
  try {
    const data = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return data && data.kind === 'v2_notepad'
  } catch (e) {
    return false
  }
}

function parseNotepadData(item) {
  const fallback = { tasks: [], scratchpad: '' }
  if (!item.item_metadata) return fallback
  try {
    const data = typeof item.item_metadata === 'string'
      ? JSON.parse(item.item_metadata)
      : item.item_metadata
    return {
      tasks: data.tasks || [],
      scratchpad: data.scratchpad || '',
    }
  } catch (e) {
    return fallback
  }
}

// Find the most recent plan item ID
const mostRecentPlanItemId = computed(() => {
  for (let i = items.value.length - 1; i >= 0; i--) {
    const item = items.value[i]
    if (item.item_type === 'system' && hasPlanData(item)) {
      return item.id
    }
  }
  return null
})

// Version key for nodeStates to force PlanVisualization re-renders
const nodeStatesKey = computed(() => {
  const states = nodeStates.value
  return Object.entries(states).map(([id, s]) => `${id}:${s.status}`).join(',')
})

// Track which plan items are expanded (collapsed by default)
const expandedPlanItems = ref(new Set())
function togglePlanExpanded(itemId) {
  if (expandedPlanItems.value.has(itemId)) {
    expandedPlanItems.value.delete(itemId)
  } else {
    expandedPlanItems.value.add(itemId)
  }
}
function isPlanExpanded(itemId) {
  return expandedPlanItems.value.has(itemId)
}

// Get merged execution state: static from plan item + live from websocket
function getMergedExecutionState(item) {
  const planData = getPlanData(item)
  const staticState = planData._execution_state || {}

  // Only merge live nodeStates for the most recent plan
  // Old plans should just show their static/saved state
  const isMostRecent = item.id === mostRecentPlanItemId.value

  if (!isMostRecent) {
    // Old plan - return static state only
    return staticState
  }

  // Most recent plan - merge static with live websocket updates
  const mergedNodeStates = { ...(staticState.node_states || {}) }
  for (const [nodeId, liveState] of Object.entries(nodeStates.value)) {
    mergedNodeStates[nodeId] = liveState
  }

  return {
    ...staticState,
    node_states: mergedNodeStates,
    running_nodes: runningNodes.value
  }
}

// Get plan control button states for a plan item
function getPlanControlState(item) {
  const planData = getPlanData(item)
  const status = planData.status || 'pending'

  // Only the most recent plan can have active controls
  const isMostRecent = item.id === mostRecentPlanItemId.value

  return {
    status,
    // Show cancel only for plans that are actually running (use plan's own status, not agentRunning)
    // This correctly handles: old finished plans, reload scenarios, planning phase
    showCancel: isMostRecent && status === 'running',
    // Show rerun for the most recent plan that's not running (completed, interrupted, or failed)
    showRerun: isMostRecent && status !== 'running' && ['completed', 'interrupted', 'failed'].includes(status),
    // Is this plan currently active?
    isActive: isMostRecent && status === 'running',
  }
}

// Every chat entry opens this same live sequence. A clicked reference that is
// not represented in the transcript collector remains reachable for this chat.
const slideshowReferenceIds = ref([])
watch(chatId, () => {
  slideshowReferenceIds.value = []
  sheetSlideshow.value = null
  artifactSlideshow.value = null
  slideshowReturn = null
  exitSlideshow()
})

// The server, profile and chat a multi-request read belongs to.
const transcriptScope = () => `${getApiBase()}|${getCurrentProfileId()}|${chatId.value}`

// The slideshow's sequence covers the whole chat, not just the loaded
// transcript: media-bearing items older than it are paged in on their own
// (only=media) when the slideshow opens and as it browses toward the start.
const olderChatMedia = ref({ scope: null, items: [], cursor: null, done: false })
const chatMediaEntries = computed(() => {
  const state = olderChatMedia.value
  const first = items.value[0]?.id ?? Number.POSITIVE_INFINITY
  const older = state.scope === transcriptScope() ? state.items.filter(item => item.id < first) : []
  return collectChatMedia(older.length ? [...older, ...items.value] : items.value)
})

// Like copying, media paging must stay in the server, profile and chat it
// started in (requests carry the current profile), so any change of those,
// leaving the view or closing the slideshow cancels it.
let olderChatMediaAbort = null
function cancelOlderChatMedia() {
  olderChatMediaAbort?.abort()
  olderChatMediaAbort = null
}

async function loadOlderChatMedia() {
  const scope = transcriptScope()
  const requestChatId = chatId.value
  const state = olderChatMedia.value
  const fresh = state.scope !== scope
  if (olderChatMediaAbort || (!fresh && state.done)) return
  // Nothing is older than a fully loaded transcript.
  const cursor = fresh ? (hasMore.value ? pageCursor : null) : state.cursor
  if (cursor == null) return
  const abort = new AbortController()
  olderChatMediaAbort = abort
  const current = () => !abort.signal.aborted && transcriptScope() === scope
  try {
    // The server returns only records that show media, but bounds its scan,
    // so a page can come back empty with more to read. Keep reading until a
    // page adds media or the start is reached.
    let next = cursor
    for (;;) {
      const response = await fetch(`/api/chats/${requestChatId}/items?only=media&limit=100&before_id=${next}`, { signal: abort.signal })
      if (!current() || !response.ok) return
      const data = await response.json()
      if (!current()) return
      const page = data.items.reverse()
      next = data.next_before_id ?? (page.length ? page[0].id : null)
      const kept = olderChatMedia.value.scope === scope ? olderChatMedia.value.items : []
      olderChatMedia.value = {
        scope,
        items: [...page, ...kept],
        cursor: next,
        done: !data.has_more || next == null,
      }
      if (collectChatMedia(page).length || olderChatMedia.value.done) return
    }
  } catch (error) {
    if (current()) console.error('Error loading older chat media:', error)
  } finally {
    if (olderChatMediaAbort === abort) olderChatMediaAbort = null
  }
}
watch(chatId, cancelOlderChatMedia)
watch(getCurrentProfileId, cancelOlderChatMedia)
watch(() => slideshowState.active, active => { if (!active) cancelOlderChatMedia() })
onDeactivated(cancelOlderChatMedia)
onUnmounted(cancelOlderChatMedia)

function onSlideshowIndex(index) {
  slideshowIndex = index
  if (artifactSlideshow.value) return
  if (sheetSlideshow.value) {
    const entry = sheetSlideshow.value.list[index]
    if (entry) sheetSlideshow.value.sheet.markSeen([entry.mediaId])
    return
  }
  if (index < 10) loadOlderChatMedia()
}

// A contact sheet's slideshow: the app's slideshow over the sheet's media in
// sheet order, with the sheet's rating and comments in the control bar.
const sheetSlideshow = shallowRef(null)
const sheetReviewing = computed(() => !!sheetSlideshow.value && !sheetSlideshow.value.sheet.readonly.value)
// The sheet entry a slideshow item shows.
function sheetSlideshowEntry(item) {
  return sheetSlideshow.value?.list.find(entry => `sheet:${entry.mediaId}` === item?._slideshowItemKey) ?? null
}
// The artifact's versions (not a set's members): the bar shows which one.
const artifactVersions = computed(() => !!artifactSlideshow.value?.some(entry => entry.revisionId != null))
// The hosts' keys: a stars sheet's 1–5 (the same number clears), the
// artifact's [ older and ] newer version.
function slideshowContextKey(key, { item, goTo }) {
  if (sheetReviewing.value) {
    const sheet = sheetSlideshow.value.sheet
    const anchor = pictureAnchor(sheet.root.value, sheetSlideshowEntry(item))
    if (!anchor || sheet.ratingStyle(anchor) !== 'stars') return null
    const stars = starsForKey(key, sheet.reviewOf(anchor).stars)
    if (stars === undefined) return null
    sheet.setReview(anchor, { stars })
    return stars ? { text: `${stars}★`, tone: 'text-amber-400' } : 'Rating cleared'
  }
  if (artifactVersions.value) {
    const entries = artifactSlideshow.value
    const index = entries.findIndex(entry => entry.key === item?._slideshowItemKey)
    const target = index === -1 ? undefined : versionIndexForKey(key, index, entries.length)
    if (target === undefined) return null
    if (target !== index) goTo(target)
    const revision = artifactStage.revisions.value.find(rev => rev.id === entries[target].revisionId)
    return revision ? `v${revision.revision_number}` : true
  }
  return null
}
const sheetSlideshowKeys = computed(() => (sheetSlideshow.value?.list || []).map(entry => `sheet:${entry.mediaId}`))
const sheetSlideshowLabels = computed(() => Object.fromEntries((sheetSlideshow.value?.list || [])
  .map(entry => [`sheet:${entry.mediaId}`, entry.caption || entry.section || ''])))
function openSheetSlideshow({ list, index, sheet }) {
  if (!list.length) return
  artifactSlideshow.value = null
  slideshowReturn = null
  sheetSlideshow.value = { list, sheet }
  sheet.markSeen([list[index]?.mediaId].filter(id => id != null))
  enterSlideshow({
    totalCount: list.length,
    startIndex: index,
    pageProvider: async (pageNumber, pageSize) => {
      const slice = list.slice(pageNumber * pageSize, (pageNumber + 1) * pageSize)
      const itemsById = await getMediaItemsBatch(slice.map(entry => entry.mediaId), { includeTrashed: true })
      return slice.map(entry => {
        const item = itemsById.get(Number(entry.mediaId))
        return item
          ? { ...item, _slideshowItemKey: `sheet:${entry.mediaId}` }
          : { id: entry.mediaId, file_hash: null, _placeholder: true, _slideshowItemKey: `sheet:${entry.mediaId}` }
      })
    },
    randomized: false,
    randomSeed: null,
  })
}
provide(SHEET_SLIDESHOW, openSheetSlideshow)
// Where the open slideshow should hand back to: the collection it was opened
// from (chat item id), or the artifact panel. Updated as the slideshow moves.
let slideshowIndex = 0
let slideshowReturn = null

function closeSlideshow() {
  const ended = slideshowReturn
  const index = slideshowIndex
  const artifactEntry = artifactSlideshow.value?.[index] ?? null
  const chatEntry = !sheetSlideshow.value && !artifactSlideshow.value ? liveChatMediaEntries.value[index] ?? null : null
  sheetSlideshow.value = null
  artifactSlideshow.value = null
  slideshowReturn = null
  // A reference opened for one slideshow is not part of the chat's sequence.
  slideshowReferenceIds.value = []
  exitSlideshow()
  if (artifactEntry && artifactStage.findRevision(artifactEntry.revisionId)) {
    artifactStage.viewRevision(artifactEntry.revisionId)
  } else if (ended?.collectionItemId != null) {
    returnToCollection(ended.collectionItemId, collectionRowOf(chatEntry, ended.collectionItemId))
  }
}

// Back from a slideshow opened from a collection: the collection shows the image
// the slideshow ended on (if it is one of the collection's), and has focus.
function returnToCollection(itemId, row) {
  const find = () => document.querySelector(`[data-testid="media-collection"][data-collection-item="${itemId}"]`)
  if (!find()) return
  if (row != null) mediaCollections.viewState(itemId, () => 'preview').active = row
  nextTick(() => {
    const root = find()
    if (!root) return
    ;(root.querySelector('[data-tile][tabindex="0"]') || root).focus()
  })
}

// A version saved from the preview panel comes into view at once; its item in
// the transcript follows over the socket.
function onControlsSaved(saved) {
  if (saved?.asset_id != null) artifactStage.openOnAsset(Number(saved.asset_id), saved.revision_id ?? null)
}

// The artifact panel's slideshow walks that asset's versions; ← from v3 is v2.
const artifactSlideshow = shallowRef(null)
const artifactSlideshowLabels = computed(() => Object.fromEntries((artifactSlideshow.value || []).map(entry => [entry.key, entry.label])))
function openArtifactSlideshow(mediaId) {
  const entries = artifactRevisionEntries(artifactStage.revisions.value)
  const viewed = artifactStage.viewedRevisionId.value
  let index = entries.findIndex(entry => entry.revisionId === viewed && entry.id === mediaId)
  if (index === -1) index = entries.findIndex(entry => entry.id === mediaId)
  if (index === -1) {
    openSlideshow(mediaId)
    return
  }
  enterEntrySlideshow(entries, index)
}
// A set or grid in the panel opens the slideshow over its members, from the
// one clicked; closing it leaves the panel on the set.
function openMemberSlideshow(mediaIds, index) {
  if (!mediaIds?.length) return
  enterEntrySlideshow(mediaIds.map((id, i) => ({ id, revisionId: null, key: `member:${i}:${id}`, label: '' })), index)
}
function enterEntrySlideshow(entries, index) {
  sheetSlideshow.value = null
  artifactSlideshow.value = entries
  slideshowReturn = null
  slideshowIndex = index
  enterSlideshow({
    totalCount: entries.length,
    startIndex: index,
    pageProvider: async (pageNumber, pageSize) => {
      const slice = entries.slice(pageNumber * pageSize, (pageNumber + 1) * pageSize)
      const itemsById = await getMediaItemsBatch(slice.map(entry => entry.id), { includeTrashed: true })
      return slice.map(entry => {
        const item = itemsById.get(Number(entry.id))
        return item
          ? { ...item, _slideshowItemKey: entry.key }
          : { id: entry.id, file_hash: null, _placeholder: true, _slideshowItemKey: entry.key }
      })
    },
    randomized: false,
    randomSeed: null,
  })
}
const liveChatMediaEntries = computed(() => [
  ...chatMediaEntries.value,
  ...slideshowReferenceIds.value
    .filter(id => !chatMediaEntries.value.some(entry => entry.id === id))
    .map(id => ({ id, key: `reference:${id}`, label: '' })),
])
const chatMediaLabels = computed(() => Object.fromEntries(liveChatMediaEntries.value.map(entry => [entry.key, entry.label])))
const liveChatMediaIds = computed(() => liveChatMediaEntries.value.map(entry => entry.id))

// Watch for new media IDs and load their markers (only for non-trashed items)
watch(liveChatMediaIds, async (newIds, oldIds) => {
  const oldSet = new Set(oldIds || [])
  const newMediaIds = [...new Set(newIds.filter(id => !oldSet.has(id)))]

  // Batch load markers for new media items
  if (newMediaIds.length > 0) {
    await loadMediaMarkersBatch(newMediaIds)
  }
}, { immediate: true })

// Status text based on current state
const statusText = computed(() => {
  if (hasActiveHITLRequest.value) {
    return 'Waiting for your input'
  }
  if (agentRunning.value) {
    return 'Agent is processing...'
  }
  if (agentPaused.value) {
    return 'Agent paused - click play to continue'
  }
  return 'Ready'
})

// Delete confirmation message
const deleteConfirmMessage = computed(() => {
  return `Are you sure you want to delete "${chat.value?.name}"? This cannot be undone.`
})


// Load chat details
async function loadChat() {
  loadError.value = false
  try {
    const response = await fetch(`/api/chats/${chatId.value}`)
    if (!response.ok) {
      throw new Error('Failed to load chat')
    }
    chat.value = await response.json()
    await fetchAvailableModels(chat.value?.project_id, true)

    // Sync auto-delete duration: ensure chat's generation_settings has the current profile value
    // This fixes the issue where new chats don't have auto_delete_duration set
    await syncAutoDeleteToChat()
    void loadQueue(chatId.value)

  } catch (error) {
    console.error('Error loading chat:', error)
    loadError.value = true
  }
}

// Sync the profile's auto-delete duration to the chat's generation_settings if not already set
async function syncAutoDeleteToChat() {
  if (!chat.value) return

  const genSettings = chat.value?.generation_settings || {}
  const currentSettings = typeof genSettings === 'string' ? JSON.parse(genSettings) : genSettings

  // Only sync if the chat doesn't already have an auto_delete_duration set
  if (!currentSettings.auto_delete_duration) {
    try {
      const updatedSettings = {
        ...currentSettings,
        auto_delete_duration: CHAT_AUTO_DELETE_DURATION
      }

      const response = await fetch(`/api/chats/${chatId.value}`, {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          generation_settings: JSON.stringify(updatedSettings)
        })
      })

      if (response.ok) {
        const updatedChat = await response.json()
        chat.value = updatedChat
      }
    } catch (error) {
      console.error('Error syncing auto-delete duration to chat:', error)
    }
  }
}

// Sync agent status from backend (recovers from stale frontend state after server restart)
async function syncAgentStatus() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/plan-status`)
    if (!response.ok) return

    const data = await response.json()

    if (!data.has_plan) {
      // No active plan - agent is idle
      agentRunning.value = false
      agentPlanning.value = false
      agentPaused.value = false
      if (data.is_stale) {
        // Server restarted mid-v2-execution — backend cleaned up stale
        // in-progress items, reload to pick up the updated state.
        console.log('[syncAgentStatus] Server restart detected, reloading items')
        await loadItems()
      }
    } else if (data.is_stale) {
      // Plan is stale (server restarted mid-execution) - auto-cancel to recover
      console.log('Detected stale running plan, auto-cancelling to recover')
      await cancelAgent()
    } else {
      // Sync state based on plan status
      switch (data.status) {
        case 'running':
          agentRunning.value = true
          agentPlanning.value = false
          agentPaused.value = false
          break
        case 'paused':
          agentRunning.value = false
          agentPlanning.value = false
          agentPaused.value = true
          break
        case 'pending':
          // Plan exists but hasn't started - treat as planning
          agentRunning.value = false
          agentPlanning.value = true
          agentPaused.value = false
          break
        default:
          // completed, failed, interrupted - agent is idle
          agentRunning.value = false
          agentPlanning.value = false
          agentPaused.value = false
      }
    }
  } catch (error) {
    console.error('Error syncing agent status:', error)
  }
}

// Full reload - both chat metadata and items
async function reloadAll() {
  loading.value = true
  loadError.value = false
  await loadChat()
  if (!loadError.value) {
    await loadItems()
  }
  loading.value = false
}

// Update auto-delete duration - saves to both localStorage (via composable) and chat settings
async function updateAutoDeleteDuration(_duration) {
  const forcedDuration = CHAT_AUTO_DELETE_DURATION

  // Also save to chat's generation_settings for the agent to read
  if (chat.value) {
    try {
      const genSettings = chat.value?.generation_settings || {}
      const currentSettings = typeof genSettings === 'string' ? JSON.parse(genSettings) : genSettings

      const updatedSettings = {
        ...currentSettings,
        auto_delete_duration: forcedDuration
      }

      const response = await fetch(`/api/chats/${chatId.value}`, {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          generation_settings: JSON.stringify(updatedSettings)
        })
      })

      if (!response.ok) throw new Error(await response.text())
      if (response.ok) {
        const updatedChat = await response.json()
        chat.value = updatedChat
      }
    } catch (error) {
      reportActionError("Couldn't save retention.", error)
    }
  }
}

// Transcript windows (the initial load, resyncs, older pages) hold about
// this many visible items and end at a turn start, so a window boundary
// splits an activity group only inside an enormous turn. visible_limit is
// what servers without display windows answer instead.
const CHAT_WINDOW_VISIBLE = 40
const CHAT_WINDOW_QUERY = `display_limit=${CHAT_WINDOW_VISIBLE}&visible_limit=500`

// Bumped by every deletion, so a skills list read before it (a window or a
// refresh still in flight) cannot resurrect a deleted skill.
let skillsGeneration = 0

function applyServerInvokedSkills(requestChatId, names, generation) {
  if (generation !== skillsGeneration || chatId.value !== requestChatId || !Array.isArray(names)) return
  serverInvokedSkills.value = { chatId: requestChatId, names }
}

let skillsRefreshTimer = null
function refreshInvokedSkills() {
  skillsGeneration++
  clearTimeout(skillsRefreshTimer)
  // Coalesce the per-item events of a range delete.
  skillsRefreshTimer = setTimeout(async () => {
    const requestChatId = chatId.value
    const generation = skillsGeneration
    if (!requestChatId) return
    try {
      const response = await fetch(`/api/chats/${requestChatId}/invoked-skills`)
      if (!response.ok) return
      applyServerInvokedSkills(requestChatId, (await response.json()).skills, generation)
    } catch (error) {
      console.error('Error refreshing invoked skills:', error)
    }
  }, 50)
}

// Load chat items
// Full load of the newest window. Older history is paged in by loadMore().
async function loadItems() {
  // A full load replaces the transcript; a resync or older page already in
  // flight was computed against the old one and must not land after it.
  cancelPendingResync()
  historyEpoch++
  const requestChatId = chatId.value
  const skillsAt = skillsGeneration
  fullLoadsInFlight++
  try {
    // Read at once so the transcript paints without waiting on the socket.
    // If the server does not follow this chat yet, its confirmation
    // reconciles the transcript after this load lands (onLateConfirm).
    chatTopic.readProvisionally()
    const response = await fetch(`/api/chats/${requestChatId}/items?${CHAT_WINDOW_QUERY}`)
    if (!response.ok) {
      throw new Error('Failed to load chat items')
    }

    const data = await response.json()
    applyServerInvokedSkills(requestChatId, data.invoked_skills, skillsAt)

    // Debug: log loaded items summary
    console.log(`Loaded ${data.items.length} items, hasMore: ${data.has_more}`)

    // A full load is contiguous server history through its newest item, and
    // the next older page starts below its oldest (API returns newest first).
    coveredThrough = data.items.length ? data.items[0].id : Number.NEGATIVE_INFINITY
    pageCursor = data.items.length ? data.items[data.items.length - 1].id : null
    items.value = data.items.reverse()
    if (requestChatId === chatId.value) void loadQueue(requestChatId)

    const positioning = ++initialPositioning
    hasMore.value = data.has_more
    loading.value = false

    // Initialize message recall from the window's user messages, newest
    // first. Older prompts join as history pages in or on demand.
    messageHistory.value = recallTexts([...items.value].reverse())
    recallCursor = data.has_more ? pageCursor : null
    olderChatMedia.value = { scope: null, items: [], cursor: null, done: false }

    // Scroll to bottom - use multiple nextTicks to ensure render completes
    await nextTick()
    await nextTick()
    scrollToBottom()
    // Also scroll after a short delay as a fallback (images might load)
    setTimeout(() => {
      scrollToBottom()
      if (positioning !== initialPositioning) return
      initialPositioning = 0
      // Now a visible sentinel means the window is shorter than the view.
      if (hasMore.value && loadMoreSentinel.value) setupLoadMoreObserver()
    }, 100)
  } catch (error) {
    console.error('Error loading chat items:', error)
    loading.value = false
  } finally {
    // The chat was confirmed while this read was in flight: reconcile now,
    // unless the view has moved to another chat (which loads afresh).
    if (--fullLoadsInFlight === 0 && reconcileAfterLoad !== null) {
      const target = reconcileAfterLoad
      reconcileAfterLoad = null
      if (target === chatId.value) resyncItems()
    }
  }
}

// Nonzero while a full load is still scrolling to the newest messages. Until
// then the freshly rendered transcript can sit at the top, where the
// sentinel looks visible and would page in history nobody scrolled to.
let initialPositioning = 0

// Reconcile the transcript with server truth after a gap in WebSocket
// coverage (KeepAlive deactivation, socket reconnect). Broadcasts from the
// gap never arrive retroactively; without a resync the transcript stays
// stale — an active ask_user question stays invisible while the last
// activity group keeps spinning, and range deletions computed from the
// stale list orphan the unseen items.
//
// Items are merged, not swapped wholesale: same-ID items whose content changed
// (completed, failed, edited) are replaced, deletions inside the returned
// window are dropped, older paged-in history is kept, and anything the live
// path delivered while the fetch was in flight (including a message being
// sent right now) wins over the snapshot. See utils/chatReconcile.
let resyncGeneration = 0
// Live changes recorded while the current resync's fetch is in flight.
let resyncJournal = null
// Newest item ID through which the transcript holds contiguous server
// history. Only full loads and applied resyncs advance it; live appends
// never do (a socket gap can hide items before them), and superseded
// resyncs leave it alone. See utils/chatReconcile.
let coveredThrough = Number.NEGATIVE_INFINITY
// before_id for the next older page. Kept apart from the loaded items so
// paging still works when every item at the boundary has been deleted.
let pageCursor = null
// Bumped whenever the history's older boundary is replaced (full load,
// resync that resets the cursor); an older page from before is discarded.
let historyEpoch = 0

function noteLiveChange(id, item) {
  resyncJournal?.set(id, item ? toRaw(item) : null)
}

function cancelPendingResync() {
  resyncGeneration++
  resyncJournal = null
}

async function resyncItems() {
  if (!chatId.value || loading.value) return
  const requestChatId = chatId.value
  const generation = ++resyncGeneration
  const journal = new Map()
  resyncJournal = journal
  const before = new Set(toRaw(items.value).map(item => item.id))
  // The window reaches back to covered history, so after a short outage it
  // overlaps what is loaded and repairs it in place. After a long one (past
  // the server's cap) it is disjoint and replaces it, as reconcile requires.
  const reach = Number.isFinite(coveredThrough) ? `&reach_id=${coveredThrough}` : ''
  const skillsAt = skillsGeneration
  try {
    // Changes broadcast before the server follows this chat for us would
    // otherwise fall between the snapshot and the live stream.
    await chatTopic.ready()
    if (generation !== resyncGeneration || chatId.value !== requestChatId) return
    const response = await fetch(`/api/chats/${requestChatId}/items?${CHAT_WINDOW_QUERY}${reach}`)
    if (!response.ok) return
    const data = await response.json()
    // A newer resync, a chat switch, or a full reload superseded this one.
    if (generation !== resyncGeneration || chatId.value !== requestChatId || loading.value) return
    applyServerInvokedSkills(requestChatId, data.invoked_skills, skillsAt)
    const fresh = data.items.reverse()
    const result = reconcileChatItems(toRaw(items.value).map(item => toRaw(item)), fresh, {
      hasMore: data.has_more,
      before,
      journal,
      coveredThrough,
    })
    coveredThrough = result.coveredThrough
    // The server's has_more describes the transcript's start unless older
    // paged-in history survives beyond the snapshot (then paging state is
    // that history's). A complete snapshot means nothing older exists.
    if (!data.has_more || !result.olderSurvives) {
      hasMore.value = data.has_more
      // Paging now continues below the snapshot's first item, even if live
      // deletes removed it (or every snapshot item): before_id is an id
      // bound, not a lookup. An older page in flight is for the old boundary.
      const cursor = fresh.length ? fresh[0].id : null
      if (cursor !== pageCursor) {
        pageCursor = cursor
        historyEpoch++
      }
    }
    void loadQueue(chatId.value)
    if (!result.changed) return
    const container = messagesContainer.value
    const follow = !container || following
    const anchor = follow ? null : captureScrollAnchor(container)
    items.value = result.items
    await nextTick()
    if (follow) scrollToBottom()
    // If everything the reader was looking at is gone (deleted, or a stale
    // run of history replaced by a much newer snapshot), land on the newest
    // messages rather than at an arbitrary offset.
    else if (!restoreScrollAnchor(container, anchor)) scrollToBottom()
  } catch (error) {
    console.error('Error resyncing chat items:', error)
  } finally {
    if (resyncJournal === journal) resyncJournal = null
  }
}

// Keep what the reader is looking at in place when content above it changes
// size, appears, or disappears. Anchors are messages and individual activity
// steps (data-scroll-anchor). The innermost visible ones come first so text
// inside an expanded activity group stays put; their containers follow as
// fallbacks in case every recorded step was removed.
function captureScrollAnchor(container) {
  if (!container) return null
  const box = container.getBoundingClientRect()
  const visible = []
  for (const el of container.querySelectorAll('[data-scroll-anchor]')) {
    const rect = el.getBoundingClientRect()
    if (rect.bottom <= box.top || rect.top >= box.bottom || rect.height === 0) continue
    visible.push({ el, offset: rect.top - box.top })
  }
  const isLeaf = ({ el }) => !visible.some(other => other.el !== el && el.contains(other.el))
  const leaves = visible.filter(isLeaf).slice(0, 8)
  const containers = visible.filter(entry => !isLeaf(entry)).reverse()
  return [...leaves, ...containers].map(({ el, offset }) => ({ key: el.getAttribute('data-scroll-anchor'), offset }))
}

function restoreScrollAnchor(container, anchors) {
  if (!container || !anchors) return false
  const top = container.getBoundingClientRect().top
  for (const { key, offset } of anchors) {
    const el = container.querySelector(`[data-scroll-anchor="${CSS.escape(key)}"]`)
    if (!el) continue
    container.scrollTop += el.getBoundingClientRect().top - top - offset
    return true
  }
  return false
}

// Load more messages
let loadingMore = false
async function loadMore() {
  if (pageCursor == null || loadingMore) return
  loadingMore = true
  const cursor = pageCursor
  const epoch = historyEpoch
  const requestChatId = chatId.value
  // Whether to look at the sentinel again once this request settles. The
  // observer only fires on intersection changes, so a sentinel that stayed
  // visible while this request was busy (or after a page too short to push
  // it away) would otherwise never trigger another load. Not set on errors
  // or a page that made no progress, so those cannot spin.
  let rearm = false

  try {
    const response = await fetch(`/api/chats/${requestChatId}/items?limit=50&before_id=${cursor}&display_limit=${CHAT_WINDOW_VISIBLE}`)
    if (!response.ok) throw new Error('Failed to load older chat items')
    const data = await response.json()
    // A full load or a resync replaced the history's older boundary while
    // this page was in flight; prepending it would leave a hole.
    if (epoch !== historyEpoch || chatId.value !== requestChatId || pageCursor !== cursor) {
      rearm = true
      return
    }

    // Save scroll position so we can restore it after prepending
    const container = messagesContainer.value
    const scrollHeightBefore = container ? container.scrollHeight : 0

    // API returns newest first; reverse for display order.
    const present = new Set(items.value.map(item => item.id))
    // Recall gains this page's prompts unless it already reached past it.
    if (recallCursor === cursor) {
      messageHistory.value = [...messageHistory.value, ...recallTexts(data.items)]
      recallCursor = data.has_more && data.items.length ? data.items[data.items.length - 1].id : null
    }
    const older = data.items.reverse().filter(item => !present.has(item.id))
    if (older.length) items.value = [...older, ...items.value]
    if (data.items.length) {
      pageCursor = data.items[0].id
      rearm = true
    }
    hasMore.value = data.has_more

    // Restore scroll position after prepend
    if (container) {
      await nextTick()
      const scrollHeightAfter = container.scrollHeight
      container.scrollTop += scrollHeightAfter - scrollHeightBefore
    }
  } catch (error) {
    console.error('Error loading older chat items:', error)
  } finally {
    loadingMore = false
    // Re-observing reports the sentinel's current intersection, which loads
    // the next page if it is still in view.
    if (rearm && hasMore.value) {
      nextTick(() => {
        if (hasMore.value && loadMoreSentinel.value && !loadingMore) setupLoadMoreObserver()
      })
    }
  }
}

// Set up IntersectionObserver for infinite scroll
function setupLoadMoreObserver() {
  if (loadMoreObserver.value) {
    loadMoreObserver.value.disconnect()
  }
  if (!loadMoreSentinel.value) return

  loadMoreObserver.value = new IntersectionObserver(
    (entries) => {
      // A busy main thread batches several changes into one callback, oldest
      // first. Only the newest says whether the sentinel is in view now; an
      // older "out of view" entry would skip a load nothing else retries.
      if (entries[entries.length - 1].isIntersecting && hasMore.value && !initialPositioning) {
        loadMore()
      }
    },
    { root: messagesContainer.value, rootMargin: '200px 0px 0px 0px' }
  )
  loadMoreObserver.value.observe(loadMoreSentinel.value)
}

// Re-observe when hasMore changes (sentinel appears/disappears)
watch([hasMore, () => loadMoreSentinel.value], () => {
  if (hasMore.value && loadMoreSentinel.value) {
    setupLoadMoreObserver()
  } else if (loadMoreObserver.value) {
    loadMoreObserver.value.disconnect()
  }
})

// Handle Enter key in textarea
function handleEnterKey(event) {
  // Enter without shift sends the message
  sendMessage()
}

// Send "continue" to resume after an app-restart interruption. The banner
// hides automatically once the new user_message lands (chatInterrupted re-
// evaluates and the user_message short-circuits the scan).
function continueAfterInterrupt() {
  messageInput.value = 'continue'
  sendMessage()
}

// Handle up/down arrow keys for message history
function handleKeyDown(event) {
  if (event.defaultPrevented) return
  // ESC while the agent is running stops it — mirrors clicking the Stop button.
  if (event.key === 'Escape' && showStopButton.value) {
    event.preventDefault()
    stopAgent()
    return
  }

  if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return

  const textarea = messageInputRef.value
  if (!textarea) return

  if (event.key === 'ArrowUp') {
    // Only navigate history if at start of input or input is empty
    if (textarea.selectionStart === 0 && textarea.selectionEnd === 0) {
      event.preventDefault()
      navigateHistory(1)  // Go back in history
    }
  } else if (event.key === 'ArrowDown') {
    // Only navigate history if at end of input
    const atEnd = textarea.selectionStart === messageInput.value.length
    if (atEnd && historyIndex.value >= 0) {
      event.preventDefault()
      navigateHistory(-1)  // Go forward in history
    }
  }
}

// Recall texts for user messages (newest first in, newest first out). Strip
// baked-in flow-reference headers so arrow-up navigation surfaces the user's
// pristine text rather than the transport markdown.
function recallTexts(itemsNewestFirst) {
  return itemsNewestFirst
    .filter(item => item.item_type === 'user_message' && !item.parent_item_id && item.message_text
      && !backgroundNotice(item) && !timerNotice(item) && !agentNotice(item) && !agentFrom(item))
    .map(item => parseMessageReferences(item.message_text).text || item.message_text)
}

// before_id for prompts older than recall holds; null when none remain.
let recallCursor = null
let recallLoading = false

// Like media paging, a recall fetch belongs to the server, profile and chat
// it started in; any change of those or leaving the view cancels it.
let recallAbort = null
function cancelRecallFetch() {
  recallAbort?.abort()
  recallAbort = null
}
watch(chatId, cancelRecallFetch)
watch(getCurrentProfileId, cancelRecallFetch)
onDeactivated(cancelRecallFetch)
onUnmounted(cancelRecallFetch)

// Bumped on every change to the composer text, so a recall that waited on
// the network can tell the user typed in the meantime.
let composerRevision = 0
watch(messageInput, () => { composerRevision++ }, { flush: 'sync' })

async function loadOlderPrompts() {
  if (recallCursor == null || recallLoading) return false
  const cursor = recallCursor
  const requestChatId = chatId.value
  const scope = transcriptScope()
  const abort = new AbortController()
  recallAbort = abort
  const current = () => !abort.signal.aborted && transcriptScope() === scope && recallCursor === cursor
  recallLoading = true
  try {
    const response = await fetch(`/api/chats/${requestChatId}/items?only=prompts&limit=50&before_id=${cursor}`, { signal: abort.signal })
    if (!current() || !response.ok) return false
    const data = await response.json()
    if (!current()) return false
    messageHistory.value = [...messageHistory.value, ...recallTexts(data.items)]
    recallCursor = data.has_more && data.items.length ? data.items[data.items.length - 1].id : null
    return true
  } catch (error) {
    if (current()) console.error('Error loading older prompts:', error)
    return false
  } finally {
    recallLoading = false
    if (recallAbort === abort) recallAbort = null
  }
}

async function navigateHistory(direction) {
  const newIndex = historyIndex.value + direction

  // Going up (back in history)
  if (direction > 0) {
    if (newIndex >= messageHistory.value.length) {
      // At the oldest loaded prompt: fetch older ones, then step only if
      // the reader is still here, in the same scope, and has not typed.
      const length = messageHistory.value.length
      const scope = transcriptScope()
      const revision = composerRevision
      const loaded = await loadOlderPrompts()
      if (
        loaded
        && transcriptScope() === scope
        && composerRevision === revision
        && historyIndex.value === newIndex - 1
        && messageHistory.value.length > length
      ) {
        navigateHistory(1)
      }
      return
    }

    // Save current input when first entering history
    if (historyIndex.value === -1) {
      savedCurrentInput.value = messageInput.value
    }

    historyIndex.value = newIndex
    messageInput.value = messageHistory.value[newIndex]
  }
  // Going down (forward in history)
  else {
    if (newIndex < -1) return

    historyIndex.value = newIndex

    if (newIndex === -1) {
      // Restore saved current input
      messageInput.value = savedCurrentInput.value
    } else {
      messageInput.value = messageHistory.value[newIndex]
    }
  }
}

// One liveness gate for every transcript activity dot: a tool call or thought
// that never recorded a result only reads as running while a turn is. After
// that it settles into the quiet terminal look (no dot, tertiary label).
const activityLive = computed(() => !!(agentRunning.value || agentPlanning.value))

// While a turn runs (or a send is in flight), the composer steers into it
// instead of starting a new one.
function agentBusyForComposer() {
  return ((agentRunning.value || agentPlanning.value) && !hasActiveHITLRequest.value) || sending.value
}

// The revision the person is looking at, when it isn't simply the newest.
function baseArtifactContext() {
  if (dockPinnedRevision.value) {
    return {
      asset_id: dockPinnedRevision.value.assetId,
      revision_id: dockPinnedRevision.value.revisionId,
      revision_number: dockPinnedRevision.value.revisionNumber,
    }
  }
  if (
    !narrow.value
    && !artifactStage.workspaceFile.value
    && artifactStage.stageOpen.value
    && artifactStage.collectionItemId.value == null
    && !artifactStage.onNewest.value
    && artifactStage.assetId.value != null
  ) {
    return {
      asset_id: artifactStage.assetId.value,
      revision_id: artifactStage.viewedRevisionId.value,
      revision_number: artifactStage.viewedRevision.value?.revision_number ?? null,
    }
  }
  return null
}

// Unsaved control changes on the viewed revision, on any revision: the agent
// starts from what is on screen. Null when they would not ride along.
const ridingControls = computed(() => {
  const item = viewedControlsItem.value
  if (!item || !viewedControls.dirty.value) return null
  const base = baseArtifactContext()
  if (base && (base.asset_id !== item.asset_id || base.revision_id !== artifactStage.viewedRevisionId.value)) return null
  return {
    asset_id: item.asset_id,
    revision_id: artifactStage.viewedRevisionId.value,
    revision_number: item.revision_number ?? null,
    unsaved_props: { ...viewedControls.changes.value },
    unsaved_note: viewedControls.note.value,
  }
})

/** A part of the open video goes into the next message, with words for it when none are written yet. */
function referVideoItem({ ask, ...reference }) {
  if (reference.refKey) useFlowReferences(chatId).add(reference)
  if (ask && !messageInput.value.trim()) messageInput.value = ask
  // On a phone the message is on another screen.
  if (isCompact.value) artifactStage.close()
  nextTick(() => chatInputBoxRef.value?.focus?.())
}

// The video open beside the chat goes along with a message, on its newest
// version too: the agent hears what is in it and what is selected.
function openVideoContext() {
  const rev = artifactStage.viewedRevision.value
  if (narrow.value || !artifactStage.stageOpen.value || artifactStage.workspaceFile.value || artifactStage.collectionItemId.value != null
    || artifactStage.assetId.value == null || !rev || !canEditVideos.value || getMediaType({ file_format: rev.file_format }) !== 'video') return null
  return withVideoSelection({ asset_id: artifactStage.assetId.value, revision_id: rev.id, revision_number: rev.revision_number ?? null })
}

function buildArtifactContext() {
  const base = openVideoContext() ?? baseArtifactContext()
  const riding = ridingControls.value
  return riding ? { ...base, ...riding } : base
}

function takeComposerSubmission() {
  if (noUsableChatModels.value) return null
  if (isChatModelUnavailable.value) {
    addToast(modelUnavailableMessage.value, 'error')
    return null
  }
  if (chatInputBoxRef.value?.uploading) return null

  const rawText = messageInput.value
  const userMessage = rawText.trim()
  const rawAttachments = [...inputAttachments.value]
  if (!userMessage && rawAttachments.length === 0 && !hasRecalledSelectedMedia.value) return null

  const model = selectedChatModel.value
  if (rawAttachments.some(a => !a.workspace_ref) && modelRejectsImageInput(model)) {
    addToast(`${model.name} can't use images. Choose another model.`, 'error')
    return null
  }

  // It's on its way: give the screen back to the conversation.
  dismissKeyboard()

  const sendingChatId = chatId.value
  const sendingScope = chatLiveScope()
  const sendingProfileId = getCurrentProfileId() || ''
  const sendingDraftKey = sendingChatId != null ? makeStorageKey('chat', sendingChatId, 'draft') : ''
  const sendingDraft = composerDraft.value
  const refsApi = useFlowReferences(sendingChatId, sendingProfileId)
  const clearedRefs = [...refsApi.items.value]
  const header = clearedRefs.length > 0 ? formatReferencesForMessage(clearedRefs) : ''
  const messageText = header
    ? (userMessage ? `${header}\n\n${userMessage}` : header)
    : userMessage

  const attachments = rawAttachments.map(a => ({
    media_id: a.media_id || null,
    path: a.path || null,
    filename: a.filename || null,
    workspace_ref: a.workspace_ref || null,
  }))
  const attachmentMediaIds = attachments.filter(a => a.media_id).map(a => a.media_id)
  const recalledSelectedMediaIds = Array.isArray(sendingDraft.recalledSelectedMediaIds)
    ? [...sendingDraft.recalledSelectedMediaIds]
    : null
  const recalledArtifactContext = sendingDraft.recalledArtifactContext ?? null
  const allSelectedIds = Array.from(new Set([
    ...(selectedMediaIds.value.length > 0 ? selectedMediaIds.value : []),
    ...(recalledSelectedMediaIds || []),
    ...attachmentMediaIds,
  ]))

  if (userMessage) messageHistory.value.unshift(userMessage)
  historyIndex.value = -1
  savedCurrentInput.value = ''

  messageInput.value = ''
  inputAttachments.value = []
  sendingDraft.recalledSelectedMediaIds = null
  sendingDraft.recalledArtifactContext = null
  if (clearedRefs.length > 0) refsApi.clear()
  nextTick(() => {
    if (messageInputRef.value) messageInputRef.value.style.height = 'auto'
    if (textareaScrollRef.value) textareaScrollRef.value.scrollTop = 0
  })

  const restore = () => {
    if (
      sendingChatId != null
      && sendingDraftKey
      && (sendingScope !== chatLiveScope() || isProfileReloading() || !isWorkspaceReadyFor(sendingProfileId))
    ) {
      upsertRecalledStash(sendingDraftKey, {
        id: `restore-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        text: messageText,
        attachments: rawAttachments,
        selected_media_ids: recalledSelectedMediaIds || [],
        artifact_context: recalledArtifactContext,
        mode: 'queue',
        steering: false,
      }, { pendingDelete: false })
      return
    }
    if (!sendingDraft.text) sendingDraft.text = rawText
    else if (rawText) sendingDraft.text = `${rawText}\n${sendingDraft.text}`
    sendingDraft.attachments = [
      ...rawAttachments,
      ...sendingDraft.attachments.filter(a =>
        !rawAttachments.some(b => a.media_id ? a.media_id === b.media_id : JSON.stringify(a) === JSON.stringify(b))
      ),
    ]
    if (recalledSelectedMediaIds && recalledSelectedMediaIds.length > 0) {
      sendingDraft.recalledSelectedMediaIds = Array.from(new Set([
        ...recalledSelectedMediaIds,
        ...(sendingDraft.recalledSelectedMediaIds || []),
      ]))
    }
    if (recalledArtifactContext && !sendingDraft.recalledArtifactContext) {
      sendingDraft.recalledArtifactContext = recalledArtifactContext
    }
    for (const r of clearedRefs) refsApi.add(r)
  }

  return {
    sendingChatId,
    sendingScope,
    payload: {
      message_text: messageText,
      selected_media_ids: allSelectedIds.length > 0 ? allSelectedIds : null,
      attachments: attachments.length > 0 ? attachments : null,
      artifact_context: recalledArtifactContext ?? buildArtifactContext(),
    },
    restore,
  }
}

async function readErrorDetail(response: Response): Promise<string> {
  const raw = await response.text()
  if (!raw) return ''
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed.detail === 'string') return parsed.detail
  } catch { /* Non-JSON response body */ }
  return raw
}

async function loadQueue(targetChatId = chatId.value, targetScope = chatLiveScope()) {
  if (targetChatId == null || targetScope !== chatLiveScope()) return
  const epoch = getQueueConnectionEpoch()
  const minWsRevision = getQueueWsRevision(targetChatId, targetScope)
  const targetDraftKey = makeStorageKey('chat', targetChatId, 'draft')
  const checkIds = pendingRecallIds(targetDraftKey)
  const query = checkIds.length > 0
    ? `?check_ids=${encodeURIComponent(checkIds.join(','))}`
    : ''
  try {
    const response = await fetch(`/api/chats/${targetChatId}/queue${query}`)
    if (!response.ok) return
    const data = await response.json()
    const items: QueuedMessage[] = Array.isArray(data.items) ? data.items : []
    const applied = applyQueueSnapshot(targetChatId, targetScope, items, {
      version: data.queue_version,
      minWsRevision,
      epoch,
    })
    if (targetScope === chatLiveScope() && epoch === getQueueConnectionEpoch()) {
      if (data.item_states && typeof data.item_states === 'object') {
        reconcilePendingRecalls(targetDraftKey, data.item_states)
      }
      if (targetChatId === chatId.value && (applied || data.item_states)) {
        consumeStashedRecalls(targetChatId)
      }
    }
  } catch (error) {
    console.warn('Could not load chat queue:', error)
  }
}

function consumeStashedRecalls(targetChatId: number | string | null): void {
  if (targetChatId == null || isProfileReloading()) return
  const currentProfileId = getCurrentProfileId() || ''
  if (!isWorkspaceReadyFor(currentProfileId, { requireConfigured: true })) return
  const draftKey = makeStorageKey('chat', targetChatId, 'draft')
  const items = consumeRecalledStash(draftKey)
  if (items.length === 0) return
  for (const item of items) {
    restoreQueuedItemToComposer(targetChatId, item)
  }
  if (isServerMode()) flushWorkspace()
}

function restoreQueuedItemToComposer(
  targetChatId,
  item: QueuedMessage,
  captured?: {
    draft: ReturnType<typeof getChatDraft>
    refsApi: ReturnType<typeof useFlowReferences>
    scope: string
  },
) {
  if (!item || targetChatId == null) return
  const draft = captured?.draft ?? getChatDraft(targetChatId)
  const refsApi = captured?.refsApi ?? useFlowReferences(targetChatId)
  const targetScope = captured?.scope ?? chatLiveScope()
  const { refs, text } = parseMessageReferences(item.text || '')
  for (const r of refs) refsApi.add(r)
  if (text) {
    draft.text = draft.text ? `${text}\n${draft.text}` : text
  }
  const incomingAttachments = item.attachments || []
  if (incomingAttachments.length > 0) {
    draft.attachments = [
      ...incomingAttachments,
      ...draft.attachments.filter(a =>
        !incomingAttachments.some(b => a.media_id ? a.media_id === b.media_id : JSON.stringify(a) === JSON.stringify(b))
      ),
    ]
  }
  const incomingSelected = Array.isArray(item.selected_media_ids) ? item.selected_media_ids.filter(Boolean) : []
  if (incomingSelected.length > 0) {
    draft.recalledSelectedMediaIds = Array.from(new Set([
      ...incomingSelected,
      ...(draft.recalledSelectedMediaIds || []),
    ]))
  }
  if (item.artifact_context) {
    draft.recalledArtifactContext = item.artifact_context
  }
  if (targetChatId === chatId.value && targetScope === chatLiveScope()) {
    nextTick(() => {
      autoResizeTextarea()
      messageInputRef.value?.focus()
    })
  }
}

function newInputUid(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return `q-${Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')}`
}

// Steer the composer message into the running turn. It shows at once as a
// pending bubble at the bottom of the transcript and becomes the real message
// when the agent takes it in.
async function steerComposerMessage() {
  const submission = takeComposerSubmission()
  if (!submission) return
  const { sendingChatId, sendingScope, payload, restore } = submission
  const epoch = getQueueConnectionEpoch()
  const minWsRevision = getQueueWsRevision(sendingChatId, sendingScope)
  const inputUid = newInputUid()
  const optimistic = {
    chatId: sendingChatId,
    scope: sendingScope,
    item: {
      id: inputUid,
      text: payload.message_text,
      attachments: payload.attachments || [],
      selected_media_ids: payload.selected_media_ids || [],
      artifact_context: payload.artifact_context ?? null,
      mode: 'steer' as const,
      steering: true,
      editable: false,
    },
  }
  optimisticSteers.value = [...optimisticSteers.value, optimistic]
  const dropOptimistic = () => {
    optimisticSteers.value = optimisticSteers.value.filter(o => o.item.id !== inputUid)
  }
  try {
    const response = await fetch(`/api/chats/${sendingChatId}/queue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...payload, mode: 'steer', input_uid: inputUid }),
    })
    if (!response.ok) {
      dropOptimistic()
      restore()
      reportActionError("Couldn't send message.", await response.text())
      return
    }
    const data = await response.json()
    applyQueueSnapshot(sendingChatId, sendingScope, data.items || [], {
      version: data.queue_version,
      minWsRevision,
      epoch,
    })
    const sameChat = sendingChatId === chatId.value && sendingScope === chatLiveScope()
    // The turn ended just before this landed, so the server started a new one
    // with it: the real message replaces the bubble.
    if (sameChat && data.status === 'sent' && data.item?.id != null && !items.value.some(i => i.id === data.item.id)) {
      const insertIdx = items.value.findIndex(i => i.id > data.item.id)
      if (insertIdx === -1) items.value.push(data.item)
      else items.value.splice(insertIdx, 0, data.item)
    }
    dropOptimistic()
    if (sameChat && data.status === 'sent') {
      suppressingPostStop.value = false
      agentRunning.value = true
    }
  } catch (error) {
    dropOptimistic()
    restore()
    reportActionError("Couldn't send message.", error)
  }
}

// Take back a pending message the agent hasn't picked up yet.
async function retractPendingMessage(id: string) {
  if (messageQueue.value.find(m => m.id === id)?.held) {
    await recallHeldMessageToComposer(id)
    return
  }
  const targetChatId = chatId.value
  const targetScope = chatLiveScope()
  if (targetChatId == null) return
  const epoch = getQueueConnectionEpoch()
  const minWsRevision = getQueueWsRevision(targetChatId, targetScope)
  try {
    const response = await fetch(`/api/chats/${targetChatId}/queue/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    })
    if (response.status === 409) {
      addToast('That message was already picked up.', 'info')
      await loadQueue(targetChatId, targetScope)
      return
    }
    if (response.status === 404) {
      await loadQueue(targetChatId, targetScope)
      return
    }
    if (!response.ok) {
      reportActionError("Couldn't take back message.", await response.text())
      return
    }
    const data = await response.json()
    applyQueueSnapshot(targetChatId, targetScope, data.items || [], {
      version: data.queue_version,
      minWsRevision,
      epoch,
    })
  } catch (error) {
    reportActionError("Couldn't take back message.", error)
  }
}

// A follow-up a Stop paused never goes out on its own, so its × brings it back
// to the composer to send again. Journaled before the request so a lost
// response (reload, navigation) still recovers it exactly once.
async function recallHeldMessageToComposer(id: string) {
  const targetChatId = chatId.value
  const targetScope = chatLiveScope()
  if (targetChatId == null) return
  const targetProfileId = getCurrentProfileId() || ''
  const targetDraftKey = makeStorageKey('chat', targetChatId, 'draft')
  if (!beginInFlightRecall(targetDraftKey, id)) return
  const targetDraft = getChatDraft(targetChatId)
  const targetRefsApi = useFlowReferences(targetChatId, targetProfileId)
  const snapshot = messageQueue.value.find(m => m.id === id)
  // Reuse any existing pending recall token so retrying after a reload
  // still matches if the earlier DELETE?recall=1 commits while the retry runs.
  const recallToken = getPendingRecallToken(targetDraftKey, id) || (
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  )
  const epoch = getQueueConnectionEpoch()
  const minWsRevision = getQueueWsRevision(targetChatId, targetScope)
  // Write-ahead journal before DELETE?recall=1 so navigating or reloading before
  // the response returns still recovers the item if the server commits the recall.
  if (snapshot) {
    upsertRecalledStash(targetDraftKey, snapshot, { pendingDelete: true, recallToken })
  }
  let reconcileInFinally = false
  try {
    const params = new URLSearchParams({ recall: '1', recall_token: recallToken })
    const response = await fetch(`/api/chats/${targetChatId}/queue/${encodeURIComponent(id)}?${params.toString()}`, {
      method: 'DELETE',
    })
    if (response.status === 409) {
      removeRecalledStashById(targetDraftKey, id)
      addToast('That message was already picked up.', 'info')
      reconcileInFinally = true
      return
    }
    if (response.status === 404) {
      // Do not clear the journal: an earlier DELETE?recall=1 (e.g. before reload)
      // may have just committed on the server. Reconcile via item_states after
      // releasing in-flight ownership.
      reconcileInFinally = true
      return
    }
    if (!response.ok) {
      // Keep the journal intact for ambiguous failures (e.g. 502 after commit)
      // and reconcile against authoritative item_states in finally.
      reconcileInFinally = true
      reportActionError("Couldn't take back message.", await response.text())
      return
    }
    const data = await response.json()
    const items: QueuedMessage[] = Array.isArray(data.items) ? data.items : []
    applyQueueSnapshot(targetChatId, targetScope, items, {
      version: data.queue_version,
      minWsRevision,
      epoch,
    })
    const pulled = data.deleted || snapshot
    if (pulled) {
      const canRestoreNow = (
        targetScope === chatLiveScope()
        && !isProfileReloading()
        && isWorkspaceReadyFor(targetProfileId)
      )
      if (canRestoreNow) {
        if (claimRecallForRestore(targetDraftKey, id)) {
          restoreQueuedItemToComposer(targetChatId, pulled, {
            draft: targetDraft,
            refsApi: targetRefsApi,
            scope: targetScope,
          })
          if (isServerMode()) flushWorkspace()
        }
      } else {
        // Profile switched, reloading, or workspace detached while DELETE was in
        // flight: promote the journal entry to confirmed so the originating
        // profile restores it once its workspace can save writes.
        upsertRecalledStash(targetDraftKey, pulled, { pendingDelete: false, recallToken })
      }
    } else {
      removeRecalledStashById(targetDraftKey, id)
    }
  } catch (error) {
    // Keep the pendingDelete journal entry intact: a page reload or profile
    // navigation can abort the fetch after the server already committed DELETE.
    if (targetScope === chatLiveScope() && !isProfileReloading()) {
      reconcileInFinally = true
      reportActionError("Couldn't take back message.", error)
    }
  } finally {
    endInFlightRecall(targetDraftKey, id)
    if (reconcileInFinally && targetScope === chatLiveScope() && !isProfileReloading()) {
      void loadQueue(targetChatId, targetScope)
    }
  }
}

async function getForegroundGeneratingCount(targetChatId = chatId.value): Promise<number> {
  if (targetChatId == null) return 0
  try {
    const response = await fetch(`/api/chats/${targetChatId}/background`)
    if (!response.ok) return 0
    const counts = (await response.json()).foreground?.counts
    return counts
      ? counts.generating + counts.queued + counts.preparing + counts.waiting
      : 0
  } catch (error) {
    console.warn('Could not check for generations in progress', error)
    return 0
  }
}

function updateChatModel(slug) {
  if (chat.value) {
    chat.value.model_slug = slug
  }
}

const showModelPicker = computed(() => {
  return !!(chat.value && chatId.value)
})

const noUsableChatModels = computed(() => {
  if (modelsLoading.value || !modelsFetched.value) return false
  return selectableModels.value.length === 0
})

const hasNoStimmaBalance = computed(() => (
  resolveAgentUnavailableState({
    isAuthenticated: isAuthenticated.value,
    cloudCredits: cloudUser.value?.credits ?? null,
    cloudStatus: cloudStatus.value,
  }) === 'no-balance'
))

// The "Almost There" Connect-Stimma-Cloud CTA card renders as the trailing
// chat item after a failed turn (isLLMSetupError). When it's showing, it IS
// the messaging — the amber banner above the composer would just repeat it.
const showingConnectCloudCta = computed(() => {
  const last = items.value[items.value.length - 1]
  if (!(last?.item_type === 'error' && isLLMSetupError(last))) return false
  // State-driven dismissal: once a usable model exists again (subscription
  // landed mid-session via account_updated), the CTA's premise is gone.
  return isChatModelUnavailable.value || noUsableChatModels.value
})

// Which model this chat's next message runs on, as the server resolves it for
// sending, whether the chat saved a model of its own or inherits one. A choice
// that can't run right now (Stimma Cloud chat models off, signed out, Privacy
// Lockdown, a connection removed or turned off) runs on the next one down, for
// now. The saved choice is never rewritten: once it can run again it is used
// again. A model its server stopped serving doesn't stand in; the person is
// asked to switch. The composer's check and the model picker both go by this.
const chatModelInUse = ref(null)
let chatModelInUseRead = 0
async function readChatModelInUse() {
  const id = chatId.value
  const saved = chat.value?.model_slug ?? null
  const projectId = chat.value?.project_id ?? null
  const read = ++chatModelInUseRead
  if (id == null || !chat.value) {
    chatModelInUse.value = null
    return
  }
  let answer
  try {
    const response = await fetch(`${getApiBase()}/chats/${id}/model-in-use`)
    if (!response.ok) throw new Error(`Chat model read failed: ${response.status}`)
    answer = await response.json()
  } catch (err) {
    console.warn('Failed to read the model this chat runs on:', err)
    answer = { model_slug: saved, run_model_slug: saved || globalDefault.value, stands_in: false }
  }
  if (read !== chatModelInUseRead) return
  chatModelInUse.value = { ...answer, chatId: id, model_slug: saved, projectId }
}
// Re-read whenever the chat, its model or project, or what can run changes.
watch(
  [() => chatId.value, () => chat.value?.id, () => chat.value?.model_slug, () => chat.value?.project_id, availableModels],
  () => { void readChatModelInUse() },
  { immediate: true }
)
const chatModelInUseKnown = computed(() => {
  const answer = chatModelInUse.value
  return Boolean(answer && answer.chatId === chatId.value && answer.model_slug === (chat.value?.model_slug ?? null)
    && answer.projectId === (chat.value?.project_id ?? null))
})

const savedChatModelYields = computed(() => (
  Boolean(chat.value?.model_slug) && chatModelInUseKnown.value && chatModelInUse.value.stands_in
))

// The model this chat's next message runs on: the server's answer once known.
const runChatSlug = computed(() => (
  chatModelInUseKnown.value && chatModelInUse.value.run_model_slug
    ? chatModelInUse.value.run_model_slug
    : (chat.value?.model_slug || globalDefault.value)
))

const selectedChatModel = computed(() => getSelectableModel(runChatSlug.value))

const isChatModelUnavailable = computed(() => {
  if (modelsLoading.value) return false
  if (noUsableChatModels.value) return true
  // Until the server says what the next message runs on, say nothing.
  if (!chatModelInUseKnown.value) return false
  return Boolean(modelsFetched.value && runChatSlug.value && !selectedChatModel.value)
})

const modelUnavailableMessage = computed(() => {
  if (!isChatModelUnavailable.value) return ''
  return 'This chat’s model is no longer available. Choose another model.'
})

const modelStandInNote = computed(() => {
  if (!savedChatModelYields.value || !selectedChatModel.value) return ''
  return `This chat’s model isn’t available right now. Using ${selectedChatModel.value.name} instead.`
})

// The model this chat has saved now. A model switch repoints saved chats on
// the server, so the saved row can be ahead of what this view holds.
async function adoptSavedChatModel() {
  const id = chatId.value
  if (id == null) return false
  const response = await fetch(`${getApiBase()}/chats/${id}`)
  if (!response.ok) throw new Error(`Chat read failed: ${response.status}`)
  const saved = await response.json()
  if (chatId.value !== id || !chat.value) return false
  const moved = saved.model_slug !== chat.value.model_slug
  chat.value.model_slug = saved.model_slug
  chat.value.reasoning_effort = saved.reasoning_effort
  return moved
}

// When this chat's model can't run, follow a choice the server already moved
// (a switch whose catalog refresh landed here before its event did). Opening a
// chat only reads it; nothing here saves a model to it.
let recoveringChatModel = false
async function recoverUnavailableChatModel() {
  if (recoveringChatModel) return
  if (!modelsFetched.value || modelsLoading.value) return
  if (noUsableChatModels.value) return
  if (!chat.value || !(isChatModelUnavailable.value || savedChatModelYields.value)) return
  if (isAwaitingSwitch(availableModels.value, chat.value.model_slug || globalDefault.value)) return
  recoveringChatModel = true
  let adopted = false
  try {
    adopted = await adoptSavedChatModel()
  } catch (err) {
    console.warn('Failed to read the chat model:', err)
  } finally {
    recoveringChatModel = false
  }
  // The saved model may itself be unavailable; that one recovers as usual.
  if (adopted) void recoverUnavailableChatModel()
}

watch(
  [isChatModelUnavailable, savedChatModelYields, () => chatId.value],
  () => { void recoverUnavailableChatModel() },
  { immediate: true }
)

const imageUnsupportedMessage = computed(() => {
  if (inputAttachments.value.length === 0) return ''
  const model = selectedChatModel.value
  if (!model || !modelRejectsImageInput(model)) return ''
  return `${model.name} can't use images. Remove the image or choose another model.`
})

// Send a message from the composer (or route to server-side steer/queue when busy)
async function sendMessage() {
  if (noUsableChatModels.value) return

  if (isChatModelUnavailable.value) {
    addToast(modelUnavailableMessage.value, 'error')
    return
  }

  if (chatInputBoxRef.value?.uploading) return

  const hasMessage = messageInput.value.trim()
  const hasAttachments = inputAttachments.value.length > 0
  if (!hasMessage && !hasAttachments && !hasRecalledSelectedMedia.value) return

  // If the agent is busy or a send is already in flight, steer into the turn.
  if (agentBusyForComposer()) {
    await steerComposerMessage()
    return
  }

  const model = selectedChatModel.value
  if (inputAttachments.value.some(a => !a.workspace_ref) && modelRejectsImageInput(model)) {
    addToast(`${model.name} can't use images. Choose another model.`, 'error')
    return
  }

  const targetChatId = chatId.value
  if (hasActiveHITLRequest.value) {
    const interrupted = await interruptPendingHITLRequest()
    if (chatId.value !== targetChatId || !interrupted) return
  }

  const submission = takeComposerSubmission()
  if (!submission) return
  const { sendingChatId, payload, restore } = submission

  sending.value = true
  // Clear post-stop suppression — user is starting a new interaction,
  // so any late-arriving items from the old run should no longer be suppressed.
  suppressingPostStop.value = false
  // Mark agent as running BEFORE the request to avoid race condition
  // (agent might finish before the fetch response arrives)
  agentRunning.value = true

  let sent = false
  try {
    const response = await fetch(`/api/chats/${sendingChatId}/items`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        item_type: 'user_message',
        ...payload,
      })
    })

    if (!response.ok) {
      throw new Error('Failed to send message')
    }
    sent = true

    await response.json()
    // Don't add locally - WebSocket will broadcast it

    await nextTick()
    scrollToBottom()
  } catch (error) {
    reportActionError("Couldn't send.", error)
    if (!sent) {
      // The POST never committed, so no agent run is coming — roll back the
      // optimistic running flag, otherwise the composer deadlocks waiting for
      // an agent_stopped that will never arrive.
      agentRunning.value = false
      restore()
    }
  } finally {
    sending.value = false
  }
}


// ===== Dock: presence and attention =====
// A docked chat reports what it's doing to its dock row, and decides when to
// get the person's attention: it opens its window when something waits on
// them (any HITL request or recovery card) or a turn ends in words; a turn
// that ends with new media raises a toast carrying it instead, unless the
// window is already in view.
const chatDock = useChatDock()
const { clearUnseen: clearUnseenDot } = useUnseenActivity()
const turnMediaIds = computed(() => turnOutputMediaIds(items.value))
const latestProgress = computed(() => {
  for (let i = items.value.length - 1; i >= 0; i--) {
    const item = items.value[i]
    if (item.item_type === 'user_message') return null
    if (item.item_type === 'progress_display') {
      const data = parseProgressDisplayData(item)
      return data.status === 'in_progress' && data.total > 0 ? data : null
    }
  }
  return null
})
const dockBusy = computed(() => agentRunning.value || agentPlanning.value || sending.value)
const dockNeedsYou = computed(() => {
  if (hasActiveHITLRequest.value || chatInterrupted.value) return true
  if (dockBusy.value) return false
  // The composer's model/account recovery, with something waiting to send.
  if ((noUsableChatModels.value || isChatModelUnavailable.value) && (messageInput.value.trim() || messageQueue.value.length)) return true
  return items.value[items.value.length - 1]?.item_type === 'error'
})
const dockPresence = computed(() => {
  const progress = latestProgress.value
  const made = turnMediaIds.value
  let status = ''
  if (dockNeedsYou.value) status = hasActiveHITLRequest.value ? 'Needs an answer' : 'Needs you'
  else if (dockBusy.value) status = progress ? `${progress.title || 'Working'} · ${progress.current} of ${progress.total}` : 'Working…'
  else if (made.length) status = `Done · ${made.length} new`
  else if (turnEndedWithReply(items.value)) status = 'Replied'
  return {
    name: chat.value?.name || '',
    busy: dockBusy.value,
    needsYou: dockNeedsYou.value,
    status,
    progress: progress ? progress.current / progress.total : null,
    peekMediaIds: (made.length ? made.slice(-3) : lastSentMediaIds(items.value).slice(0, 3)),
    mcp: !!chat.value?.generation_settings?.mcp_origin,
  }
})
watch(dockPresence, (p) => {
  if (props.docked && chatId.value != null) chatDock.reportPresence(chatId.value, p)
}, { immediate: true })

function dockWindowSeen() {
  return chatId.value != null && chatDock.isOpenInDock(chatId.value) && document.hasFocus()
}
watch(dockNeedsYou, (needs, was) => {
  if (!props.docked || !needs || was || loading.value || chatId.value == null) return
  if (chatOnScreen() === chatId.value) return
  openInDock(chatId.value, 'info')
})
/** Its window opens by itself, except over a video being edited: there it says so and waits to be opened. */
function openInDock(id, tone = 'success') {
  if (!videoEditorOnScreen.value) return chatDock.open(id)
  addToast(`${chat.value?.name || 'A chat'} · ${dockPresence.value.status}`, tone, 8000, { label: 'Open', onClick: () => chatDock.open(id) })
}
watch(dockBusy, (busy, wasBusy) => {
  if (!props.docked || busy || !wasBusy || chatId.value == null) return
  if (dockNeedsYou.value || chatOnScreen() === chatId.value) return
  const id = chatId.value
  const made = turnMediaIds.value
  if (made.length) {
    if (dockWindowSeen()) return
    addToast(chat.value?.name || 'Chat finished', 'success', 8000, { label: 'Open', onClick: () => chatDock.open(id) }, {
      mediaIds: made,
      onMedia: (mediaId) => mediaDetailsModal.open(mediaId),
    })
  } else if (turnEndedWithReply(items.value)) {
    openInDock(id)
  }
})
// Seen in the dock: the sidebar's dot for this chat clears too.
watch(() => props.docked && chatId.value != null && chatDock.isOpenInDock(chatId.value), (inSight) => {
  if (inSight && document.hasFocus()) clearUnseenDot(`chat:${chatId.value}`)
})
// Opening a window shows where the chat is now: the latest, which is what
// it opened for (a question, an answer). While a row it was hidden, so it
// never followed new items down.
watch(() => props.docked && props.dockWin === 'open', async (openNow) => {
  if (!openNow) return
  await nextTick()
  requestAnimationFrame(() => requestAnimationFrame(scrollToBottom))
})
watch(() => props.docked && props.dockWin === 'open', (openNow) => {
  // Coming into sight takes this chat's queue; folding to a row steps back.
  if (!props.docked) return
  if (openNow) liveState.claim()
  else liveState.stepBack()
})
// The dock's first message for a quick action, sent once the chat is up.
function checkDockInitialMessage() {
  if (!props.docked || chatId.value == null) return
  const initial = chatDock.consumeInitial(chatId.value)
  if (!initial) return
  messageInput.value = initial.text
  for (const id of initial.mediaIds) addAttachmentFromMediaId(id)
  nextTick(() => sendMessage())
}

// ===== Input Attachments & Drag/Drop =====

function removeAttachment(index) {
  inputAttachments.value.splice(index, 1)
}

function addAttachmentFromMediaId(mediaId) {
  // Check if already attached
  if (inputAttachments.value.some(a => a.media_id === mediaId)) {
    return
  }
  inputAttachments.value.push({ media_id: mediaId })
}

// View media in browse view
function viewMedia(mediaId) {
  // TODO: Open media detail view or navigate to browse with filter
  router.push(`/browse?media=${mediaId}`)
}

function handleImageError(mediaId) {
  console.error(`Failed to load thumbnail for media_id ${mediaId}`)
  // Could add retry logic or fallback image here
}

// Job info/error modal handlers
function showJobInfo(job) {
  selectedJob.value = job
  showJobInfoModal.value = true
}

async function showJobInfoById(jobId) {
  try {
    const response = await fetch(`/api/generate/jobs/${jobId}`, {
      headers: { 'X-Profile-ID': getCurrentProfileId() }
    })
    if (response.ok) {
      const job = await response.json()
      showJobInfo(job)
    } else {
      console.error('Failed to fetch job:', await response.text())
    }
  } catch (error) {
    console.error('Error fetching job:', error)
  }
}

function showJobError(job) {
  selectedJob.value = job
  showJobErrorModal.value = true
}

function closeJobModals() {
  showJobInfoModal.value = false
  showJobErrorModal.value = false
  selectedJob.value = null
}

async function retryJob(jobId) {
  try {
    const response = await fetch(`/api/generate/jobs/${jobId}/retry`, {
      method: 'POST',
      headers: { 'X-Profile-ID': getCurrentProfileId() }
    })
    if (response.ok) {
      closeJobModals()
      // The job status will be updated on next poll - grids will show loading state
    } else {
      reportActionError("Couldn't retry job.", await response.text())
    }
  } catch (error) {
    reportActionError("Couldn't retry job.", error)
  }
}

function dismissJob(jobId) {
  // Just close the modal - the job stays failed but we don't show it anymore
  closeJobModals()
}

// Load available markers
async function loadMarkers() {
  try {
    const response = await fetch('/api/markers', {
      headers: { 'X-Profile-ID': getCurrentProfileId() }
    })
    if (response.ok) {
      availableMarkers.value = await response.json()
    }
  } catch (error) {
    console.error('Error loading markers:', error)
  }
}

// Load markers for multiple media items in one request
async function loadMediaMarkersBatch(mediaIds) {
  if (!mediaIds || mediaIds.length === 0) return

  try {
    const response = await fetch('/api/media/markers/batch-get', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': getCurrentProfileId()
      },
      body: JSON.stringify(mediaIds)
    })
    if (response.ok) {
      const markersByMedia = await response.json()
      mediaMarkers.value = {
        ...mediaMarkers.value,
        ...markersByMedia
      }
    }
  } catch (error) {
    console.error('Error loading media markers:', error)
  }
}

// Handle marker toggle
async function handleToggleMarker({ mediaId, marker }) {
  const currentMarkers = mediaMarkers.value[mediaId] || []
  const hasMarker = currentMarkers.some(m => m.id === marker.id)

  try {
    if (hasMarker) {
      // Remove marker
      const response = await fetch(`/api/media/${mediaId}/markers/${marker.id}`, {
        method: 'DELETE',
        headers: { 'X-Profile-ID': getCurrentProfileId() }
      })
      if (!response.ok) throw new Error(await response.text())
      if (response.ok) {
        mediaMarkers.value = {
          ...mediaMarkers.value,
          [mediaId]: currentMarkers.filter(m => m.id !== marker.id)
        }
      }
    } else {
      // Add marker
      const response = await fetch(`/api/media/${mediaId}/markers/${marker.id}`, {
        method: 'POST',
        headers: { 'X-Profile-ID': getCurrentProfileId() }
      })
      if (!response.ok) throw new Error(await response.text())
      if (response.ok) {
        mediaMarkers.value = {
          ...mediaMarkers.value,
          [mediaId]: [...currentMarkers, marker]
        }
      }
    }
  } catch (error) {
    reportActionError("Couldn't update marker.", error)
  }
}

// Thinking helpers - thinking is stored in assistant message metadata
function getItemMetadata(item) {
  if (!item || !item.item_metadata) return null
  return typeof item.item_metadata === 'string' ? JSON.parse(item.item_metadata) : item.item_metadata
}

// An assistant row is created when its model call starts and filled in when the
// reply lands, so its created_at is the start. Older rows lack finished_at.
function getReplyTime(item) {
  const meta = getItemMetadata(item)
  if (meta?.finished_at) return meta.finished_at
  const elapsed = Number(meta?.thinking_duration_seconds) // this call's wall time
  const start = parseServerTime(item.created_at)
  if (start && elapsed > 0) return new Date(start + elapsed * 1000).toISOString()
  return item.created_at
}

function hasThinking(item) {
  const meta = getItemMetadata(item)
  // Check metadata first, then check for raw think tags in message (streaming)
  if (meta && (meta.thinking_status || meta.thinking_content)) return true
  return isStreamingThink(item)
}

function isThinkingInProgress(item) {
  const meta = getItemMetadata(item)
  if (meta && meta.thinking_status === 'in_progress') return true
  // Also in progress if we see raw think tags (streaming, not yet parsed)
  return isStreamingThink(item)
}

function isThinkingInterrupted(item) {
  const meta = getItemMetadata(item)
  return meta && meta.thinking_status === 'failed' && meta.thinking_duration_seconds === 0
}

// Check if message contains raw <think> tags (during streaming, before backend parses them)
function isStreamingThink(item) {
  if (!item?.message_text) return false
  const text = item.message_text.toLowerCase()
  // Has opening tag but no closing tag, or has both (still streaming)
  return text.includes('<think>') || text.includes('<thinking>')
}

// Get displayable message text, stripping any raw think tags
function getDisplayText(item) {
  if (!item?.message_text) return null
  let text = item.message_text

  // Strip think/thinking tags and their content (handles partial/complete tags)
  // Pattern: from <think> or <thinking> to </think> or </thinking> or end of string
  text = text.replace(/<think(?:ing)?>([\s\S]*?)(<\/think(?:ing)?>|$)/gi, '')

  // Also strip any orphaned opening tags at the end (partial streaming)
  text = text.replace(/<think(?:ing)?>[\s\S]*$/gi, '')

  return text.trim() || null
}

function isStopEvent(item) {
  const meta = getItemMetadata(item)
  return meta && meta.stop_event
}

function replayAttachments(item) {
  return getMessageAttachments(item).filter(a => !a.deleted).map(a => ({ ...a }))
}

function getMessageAttachments(item) {
  const meta = getItemMetadata(item)
  if (!meta || !meta.attachments) return []
  return meta.attachments
}

// Cached parse of a user_message's flow-reference header, so the chip row
// and the remaining-text block don't redo the regex scan three times per
// render. Track the complete source so same-length edits invalidate, and let
// old records be collected when history or the current chat changes.
const parsedMessageCache = new WeakMap<object, { source: string; parsed: { refs: FlowReference[]; text: string } }>()
function parsedUserMessage(item: any): { refs: FlowReference[]; text: string } {
  const source = item.message_text || ''
  let cached = parsedMessageCache.get(item)
  if (!cached || cached.source !== source) {
    cached = { source, parsed: parseMessageReferences(source) }
    parsedMessageCache.set(item, cached)
  }
  return cached.parsed
}

function getMessageRefs(item: any): FlowReference[] {
  return parsedUserMessage(item).refs
}
function getMessageBodyText(item: any): string {
  const text = parsedUserMessage(item).text
  if (!text?.includes('@model:')) return text
  return text.replace(/@model:([^\s]+)/g, (token, slug) => {
    const model = availableModels.value.find(m => m.slug === slug)
    return model ? `@${model.name}` : token
  })
}

// Check if a media ID is broken/deleted
function isMediaBroken(mediaId: number): boolean {
  return brokenMediaIds.value.has(mediaId)
}

// Handle media image load error (e.g., 404 for deleted media)
function handleMediaLoadError(mediaId: number) {
  brokenMediaIds.value = new Set([...brokenMediaIds.value, mediaId])
}

// Open the generation/image details popup for an attached library item
function openMediaDetails(mediaId: number) {
  if (!mediaId || isMediaBroken(mediaId)) return
  mediaDetailsModal.open(mediaId)
}

function getAttachmentThumbnail(attachment) {
  // If attachment has a media_id, use the media thumbnail
  if (attachment.media_id) {
    return getThumbnailUrl(attachment.media_id, 128)
  }
  // If attachment has a path (uploaded file), use the reference-file endpoint
  if (attachment.path) {
    const profileId = getCurrentProfileId()
    const pin = getCachedPin(profileId)
    let url = `${getApiBase()}/generate/reference-file?path=${encodeURIComponent(attachment.path)}&profile=${encodeURIComponent(profileId)}`
    if (pin) url += `&pin=${encodeURIComponent(pin)}`
    return url
  }
  return ''
}

function getThinkingDuration(item) {
  const meta = getItemMetadata(item)
  if (!meta || meta.thinking_duration_seconds === undefined) return '?s'

  const secs = meta.thinking_duration_seconds
  if (secs < 60) {
    return `${secs.toFixed(1)}s`
  } else {
    const mins = Math.floor(secs / 60)
    const remainingSecs = (secs % 60).toFixed(0)
    return `${mins}m ${remainingSecs}s`
  }
}

function getThinkingContent(item) {
  const meta = getItemMetadata(item)
  return meta ? meta.thinking_content : null
}

function escapeHtml(text) {
  return (text || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

function tokenClass(kind) {
  const theme = resolvedTheme.value
  if (theme === 'light') {
    if (kind === 'string') return 'text-emerald-700'
    if (kind === 'keyword') return 'text-blue-700'
    if (kind === 'number') return 'text-amber-700'
    if (kind === 'comment') return 'text-zinc-500'
    if (kind === 'variable') return 'text-fuchsia-700'
    return 'text-zinc-400'
  }
  if (kind === 'string') return 'text-emerald-300'
  if (kind === 'keyword') return 'text-blue-300'
  if (kind === 'number') return 'text-amber-300'
  if (kind === 'comment') return 'text-zinc-500'
  if (kind === 'variable') return 'text-fuchsia-300'
  return 'text-zinc-600'
}

function highlightPython(code) {
  return code
    .replace(/(&quot;&quot;&quot;[\s\S]*?&quot;&quot;&quot;|&#39;&#39;&#39;[\s\S]*?&#39;&#39;&#39;|&quot;(?:\\.|[^&])*?&quot;|&#39;(?:\\.|[^&])*?&#39;)/g, `<span class="${tokenClass('string')}">$1</span>`)
    .replace(/(^|\s)(from|import|def|class|return|if|elif|else|for|while|try|except|finally|with|as|await|async|yield|lambda|pass|break|continue|in|is|not|and|or|True|False|None)(?=\s|:|\(|$)/gm, `$1<span class="${tokenClass('keyword')}">$2</span>`)
    .replace(/(^|\s)(\d+(?:\.\d+)?)(?=\s|,|\)|\]|$)/gm, `$1<span class="${tokenClass('number')}">$2</span>`)
    .replace(/(#.*)$/gm, `<span class="${tokenClass('comment')}">$1</span>`)
}

function highlightShell(code) {
  return code
    .replace(/(&quot;(?:\\.|[^&])*?&quot;|&#39;(?:\\.|[^&])*?&#39;)/g, `<span class="${tokenClass('string')}">$1</span>`)
    .replace(/(^|\s)(if|then|else|fi|for|do|done|while|case|esac|function|export|local|sudo)(?=\s|$)/gm, `$1<span class="${tokenClass('keyword')}">$2</span>`)
    .replace(/(\$\w+|\$\{[^}]+\})/g, `<span class="${tokenClass('variable')}">$1</span>`)
    .replace(/(#.*)$/gm, `<span class="${tokenClass('comment')}">$1</span>`)
}

function highlightHtml(code) {
  return code
    // HTML comments
    .replace(/(&lt;!--[\s\S]*?--&gt;)/g, `<span class="${tokenClass('comment')}">$1</span>`)
    // Tags and attributes
    .replace(/(&lt;\/?)([\w-]+)((?:\s+[\w-]+(?:=(?:&quot;[^&]*?&quot;|&#39;[^&]*?&#39;|\S+))?)*\s*\/?)(&gt;)/g, (_, open, tag, attrs, close) => {
      let highlighted = `<span class="${tokenClass('keyword')}">${open}${tag}</span>`
      if (attrs) {
        highlighted += attrs.replace(/([\w-]+)(=)(&quot;[^&]*?&quot;|&#39;[^&]*?&#39;)/g,
          `<span class="${tokenClass('variable')}">$1</span>$2<span class="${tokenClass('string')}">$3</span>`)
      }
      highlighted += `<span class="${tokenClass('keyword')}">${close}</span>`
      return highlighted
    })
}

function renderHighlightedCode(code, language = 'text') {
  return textRenderCache.get(JSON.stringify(['code', resolvedTheme.value, language, code]), () => renderHighlightedCodeUncached(code, language))
}

function renderHighlightedCodeUncached(code, language = 'text') {
  const lines = escapeHtml(code)
    .split('\n')
    .map((line, index) => {
      const highlighted = language === 'python' ? highlightPython(line) : language === 'bash' ? highlightShell(line) : language === 'html' ? highlightHtml(line) : line
      return `<div class="grid grid-cols-[auto_1fr] gap-4"><span class="select-none text-right text-xs leading-6 min-w-6 ${tokenClass('lineNumber')}">${index + 1}</span><span class="whitespace-pre">${highlighted || '&nbsp;'}</span></div>`
    })
  return lines.join('')
}

// Render markdown to HTML, with media placeholders for inline media references
const MEDIA_PLACEHOLDER_PREFIX = '<span data-stimma-media="'
const MEDIA_PLACEHOLDER_SUFFIX = '"></span>'
const MEDIA_PLACEHOLDER_RE = /<span data-stimma-media="(\d+)"><\/span>/g

function parseMediaIdFromHref(href) {
  if (!href) return null
  let m = href.match(/^media_id=(\d+)$/)
  if (m) return parseInt(m[1], 10)
  m = href.match(/^media:(\d+)$/)
  if (m) return parseInt(m[1], 10)
  return null
}

function renderMarkdown(text) {
  return textRenderCache.get(JSON.stringify(['markdown', resolvedTheme.value, text]), () => renderMarkdownUncached(text))
}

function renderMarkdownUncached(text) {
  if (!text) return ''
  const renderer = new marked.Renderer()
  renderer.code = (token) => {
    const code = typeof token === 'string' ? token : (token?.text || '')
    const lang = typeof token === 'string' ? '' : (token?.lang || '')
    const language = (lang || '').toLowerCase()
    const normalized = language === 'py' ? 'python' : language === 'sh' ? 'bash' : language
    const highlighted = renderHighlightedCode(code, normalized)
    return `<div class="rounded-lg border border-edge-subtle bg-black/20 p-3 my-3"><pre class="text-sm leading-6 select-text overflow-x-auto"><code>${highlighted}</code></pre></div>`
  }
  renderer.image = (token) => {
    const href = typeof token === 'string' ? token : (token?.href || '')
    const alt = typeof token === 'string' ? '' : (token?.text || token?.title || '')
    const mediaId = parseMediaIdFromHref(href)
    if (mediaId) {
      return `${MEDIA_PLACEHOLDER_PREFIX}${mediaId}${MEDIA_PLACEHOLDER_SUFFIX}`
    }
    return `<img src="${escapeHtmlAttribute(href)}" alt="${escapeHtmlAttribute(alt)}" />`
  }
  return sanitizeHtml(marked.parse(text, { breaks: true, async: false, renderer }))
}

// Split rendered markdown into segments of html and media references
function parseMarkdownSegments(text) {
  return textRenderCache.get(JSON.stringify(['segments', resolvedTheme.value, text]), () => parseMarkdownSegmentsUncached(text))
}

function parseMarkdownSegmentsUncached(text) {
  if (!text) return [{ type: 'html', content: '' }]
  const html = renderMarkdown(text)
  const segments = []
  let lastIndex = 0
  let mediaIndex = 0
  let match
  MEDIA_PLACEHOLDER_RE.lastIndex = 0
  while ((match = MEDIA_PLACEHOLDER_RE.exec(html)) !== null) {
    if (match.index > lastIndex) {
      segments.push({ type: 'html', content: html.slice(lastIndex, match.index) })
    }
    segments.push({ type: 'media', mediaId: parseInt(match[1], 10), mediaIndex: mediaIndex++ })
    lastIndex = match.index + match[0].length
  }
  if (lastIndex < html.length) {
    segments.push({ type: 'html', content: html.slice(lastIndex) })
  }
  return segments.length ? segments : [{ type: 'html', content: html }]
}

// Open slideshow at a specific media ID
function openSlideshow(mediaId, itemId = null, slot = null) {
  if (!mediaId) return
  sheetSlideshow.value = null
  artifactSlideshow.value = null
  // A collection's image hands the slideshow's last image back to it on close.
  slideshowReturn = itemId != null && /^row:\d+:output$/.test(slot || '') ? { collectionItemId: itemId } : null
  loadOlderChatMedia()
  if (!liveChatMediaIds.value.includes(mediaId)) slideshowReferenceIds.value.push(mediaId)

  // Select the clicked appearance, including repeated images in one message.
  // Non-transcript entry points (e.g. the attachment strip) fall back to media ID.
  const index = liveChatMediaEntries.value.findIndex(entry =>
    entry.id === mediaId && (itemId == null || entry.itemId === itemId) && (slot == null || entry.slot === slot))
  const startIndex = index !== -1 ? index : Math.max(0, liveChatMediaIds.value.indexOf(mediaId))
  slideshowIndex = startIndex

  // Create a page provider that references the reactive liveChatMediaIds
  // This way new images will be included as they complete
  const chatPageProvider = async (pageNumber, pageSize) => {
    const allEntries = liveChatMediaEntries.value  // Get current value at fetch time
    const start = pageNumber * pageSize
    const end = Math.min(start + pageSize, allEntries.length)
    const pageEntries = allEntries.slice(start, end)

    // Fetch the whole page in one batch HTTP call (include trashed items)
    const itemsById = await getMediaItemsBatch(pageEntries.map(entry => entry.id), { includeTrashed: true })
    return pageEntries.map(({ id, key }) => {
      const item = itemsById.get(Number(id))
      if (item) return { ...item, _slideshowItemKey: key }
      // Return a placeholder for truly deleted items
      return {
        id: id,
        file_hash: null,
        _placeholder: true,
        _slideshowItemKey: key
      }
    })
  }

  enterSlideshow({
    totalCount: liveChatMediaIds.value.length,
    startIndex,
    pageProvider: chatPageProvider,
    randomized: false,
    randomSeed: null
  })
}

function isLLMSetupError(item) {
  return LLM_SETUP_ERROR_TYPES.has(item?.item_metadata?.error_type)
}

// A ChatGPT plan limit offers the plan's own usage page; its address comes with the connection's status.
useAIConnections()
function isChatGPTLimit(item) {
  return item?.item_metadata?.error_type === 'chatgpt_rate_limited'
}

function getRawErrorDetails(item) {
  return item?.item_metadata?.raw_error || item?.message_text || ''
}

function isLastChatItem(item) {
  return items.value.length > 0 && items.value[items.value.length - 1]?.id === item?.id
}

async function retryAfterError() {
  if (agentRunning.value || agentPlanning.value || sending.value) return
  // Optimistically remove the trailing error item(s) — the retry should
  // leave no residue from a transient failure. The backend deletes them
  // too and broadcasts chat_item_deleted, so this just avoids a flash.
  const removed = []
  while (items.value.length > 0 && items.value[items.value.length - 1].item_type === 'error') {
    removed.unshift(items.value.pop())
  }
  try {
    const response = await fetch(`/api/chats/${chatId.value}/retry`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })
    if (!response.ok) {
      reportActionError("Couldn't retry.", await response.text())
      // Retry never started — put the error items back so the user
      // still sees what happened and can try again.
      items.value = [...items.value, ...removed]
      return
    }
    // agent_started arrives over WebSocket; set optimistically so the
    // composer flips to the stop button without a gap.
    agentRunning.value = true
  } catch (error) {
    reportActionError("Couldn't retry.", error)
    items.value = [...items.value, ...removed]
  }
}

// Remove all LLM setup error items (after successful sign-in or endpoint config)
async function clearLLMNotConfiguredErrors() {
  const errorItems = items.value.filter(
    item => item.item_type === 'error' && isLLMSetupError(item)
  )
  if (errorItems.length === 0) return
  const errorIds = new Set(errorItems.map(i => i.id))
  items.value = items.value.filter(item => !errorIds.has(item.id))
  await Promise.allSettled(
    errorItems.map(item => fetch(`/api/chats/items/${item.id}`, { method: 'DELETE' }))
  )
}

// Delete a chat item (hard delete)
async function deleteItem(itemId) {
  try {
    const response = await fetch(`/api/chats/items/${itemId}`, {
      method: 'DELETE'
    })

    if (response.ok) {
      // Remove from local items list
      items.value = items.value.filter(item => item.id !== itemId)
      refreshInvokedSkills()
    } else {
      reportActionError("Couldn't delete message.", await response.text())
    }
  } catch (error) {
    reportActionError("Couldn't delete message.", error)
  }
}

// Delete an item and all items after it
async function deleteFromHere(itemId) {
  const index = items.value.findIndex(item => item.id === itemId)
  if (index === -1) return false
  const deletingChatId = chatId.value
  const removed = items.value.slice(index)

  // Optimistically remove from local items list immediately to avoid race
  // conditions where WebSocket events (e.g. chat_item_created from a running
  // agent) push new items during the await, causing the old items to remain visible.
  items.value = items.value.slice(0, index)

  // The backend computes the range: it must also cover items this client
  // never received (broadcast while the view was deactivated). Deleting a
  // client-computed id list can leave an orphaned tool_call row that makes
  // providers reject the conversation on replay.
  try {
    const response = await fetch(`/api/chats/${deletingChatId}/items/${itemId}/delete-from-here`, { method: 'POST' })
    if (!response.ok) throw new Error(await response.text())
    if (chatId.value === deletingChatId) refreshInvokedSkills()
    return true
  } catch (error) {
    if (chatId.value === deletingChatId) {
      // Keep items received during the request, without duplicating restored rows.
      const currentIds = new Set(items.value.map(item => item.id))
      items.value.splice(index, 0, ...removed.filter(item => !currentIds.has(item.id)))
    }
    reportActionError("Couldn't delete messages.", error)
    return false
  }
}

// Handle media trashed (soft-delete) - mark status as trashed so strip filters it out
function handleMediaTrashed(mediaId: number) {
  for (const item of items.value) {
    if (item.item_type === 'media_display' && item.item_metadata?.display_data?.rows) {
      for (const row of item.item_metadata.display_data.rows) {
        if (row.output?.media_id === mediaId) {
          row.output.status = 'trashed'
        }
      }
    }
  }
}

// Handle media permanent delete - mark as broken so placeholder shows
function handleMediaPermanentDelete(mediaId: number) {
  // Add to broken set so template shows placeholder instead of trying to load
  brokenMediaIds.value = new Set([...brokenMediaIds.value, mediaId])

  // Also remove from mediaMarkers cache
  if (mediaMarkers.value[mediaId]) {
    const { [mediaId]: _, ...rest } = mediaMarkers.value
    mediaMarkers.value = rest
  }

  // Mark deleted in item data so OutputImage shows placeholder
  for (const item of items.value) {
    if (item.item_type === 'media_display' && item.item_metadata?.display_data?.rows) {
      for (const row of item.item_metadata.display_data.rows) {
        if (row.output?.media_id === mediaId) {
          row.output.deleted = true
        }
      }
    }
    // Also check attachments
    if (item.item_metadata?.attachments) {
      for (const attachment of item.item_metadata.attachments) {
        if (attachment.media_id === mediaId) {
          attachment.deleted = true
        }
      }
    }
  }
}

// Delete from here and resend the message
async function replayFromHere(item) {
  if (item.item_type !== 'user_message' || !item.message_text) return
  // A stop marker or a note to the agent can't be resent as the person's own message.
  if (isStopEvent(item) || backgroundNotice(item) || timerNotice(item) || agentNotice(item) || agentFrom(item)) return

  const parsed = parseMessageReferences(item.message_text)
  const message = parsed.refs.length > 0 ? parsed.text : item.message_text
  // Copy — getMessageAttachments returns the stored item's metadata array by
  // reference, and we must not alias it into the composer (composer edits would
  // mutate the historical message in place).
  const attachments = replayAttachments(item)

  // Abort any running agent BEFORE deleting and resending. Without this the
  // resend lands in the client-side queue behind a run whose completion event
  // may never arrive (or that we're about to orphan by deleting its items),
  // leaving the message stuck "queued" forever.
  if (!await cancelAgent()) return

  // Delete this item and all items after it
  if (!await deleteFromHere(item.id)) return

  // Set the message input and attachments, then send
  messageInput.value = message
  inputAttachments.value = attachments
  await nextTick()
  await sendMessage()
}

// Start editing a user message inline
function startEditing(item) {
  if (item.item_type !== 'user_message' || !item.message_text) return

  // Capture original bubble size before switching to edit mode
  const bubble = document.querySelector(`[data-item-id="${item.id}"] .bg-surface-raised`)
  if (bubble) {
    const rect = bubble.getBoundingClientRect()
    editingMinSize.value = { width: Math.max(200, rect.width), height: Math.max(60, rect.height) }
  } else {
    editingMinSize.value = { width: 200, height: 60 }
  }

  editingItemId.value = item.id
  // Strip the flow-reference header before showing the editor — the user
  // edits their own text only. The references were transport metadata, not
  // content; re-attaching would be done via the composer, not the editor.
  editingText.value = parseMessageReferences(item.message_text).text || item.message_text
  nextTick(() => {
    // Find the textarea by data attribute (more reliable than ref in v-for)
    const textarea = document.querySelector('[data-edit-input]')
    if (textarea) {
      textarea.focus()
      textarea.select()
      // Size to fit initial content (may grow beyond min size)
      autoResizeEditTextarea({ target: textarea })
    }
  })
}

// Cancel editing
function cancelEditing() {
  editingItemId.value = null
  editingText.value = ''
}

// Auto-resize edit textarea to fit content
function autoResizeEditTextarea(event) {
  const textarea = event?.target || document.querySelector('[data-edit-input]')
  if (!textarea) return
  // Reset height to auto to get proper scrollHeight
  textarea.style.height = 'auto'
  // Set to scrollHeight (respecting captured min height)
  const minH = editingMinSize.value.height || 60
  textarea.style.height = Math.max(minH, textarea.scrollHeight) + 'px'
}

// Submit the edited message - deletes from here and resends with new text
async function submitEditedMessage(item) {
  if (!editingText.value.trim()) {
    cancelEditing()
    return
  }

  const newMessage = editingText.value
  const editingChatId = chatId.value
  // Copy — see replayFromHere: don't alias the stored message's metadata array.
  const attachments = replayAttachments(item)

  // Abort any running agent first — see replayFromHere for why.
  if (!await cancelAgent()) return

  // Delete this item and all items after it
  if (!await deleteFromHere(item.id)) {
    if (chatId.value !== editingChatId) return
    // Removing the optimistic row blurs its editor. Restore the draft after
    // the row returns, including any text that differs from the saved message.
    editingItemId.value = item.id
    editingText.value = newMessage
    await nextTick()
    document.querySelector<HTMLTextAreaElement>('[data-edit-input]')?.focus()
    autoResizeEditTextarea(null)
    return
  }

  cancelEditing()

  // Set the message input and attachments, then send
  messageInput.value = newMessage
  inputAttachments.value = attachments
  await nextTick()
  await sendMessage()
}

// Handle keydown in edit input
function handleEditKeydown(event, item) {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    submitEditedMessage(item)
  } else if (event.key === 'Escape') {
    event.preventDefault()
    cancelEditing()
  }
}

// Copy JSON from this item onwards to clipboard (compact, one per line)
async function copyJsonFromHere(itemId) {
  const index = items.value.findIndex(item => item.id === itemId)
  if (index === -1) return
  await copyItemsJson(items.value.slice(index))
}

async function copyItemsJson(itemsToCopy) {
  // Compact JSON: one item per line, strip nulls
  const lines = itemsToCopy.map(item => JSON.stringify(stripNulls(item)))
  const text = lines.join('\n')

  const success = await copyToClipboard(text)
  if (success) {
    addToast(`Copied ${itemsToCopy.length} item${itemsToCopy.length !== 1 ? 's' : ''} to clipboard`, 'success', 2000)
  } else {
    addToast('Failed to copy to clipboard', 'error', 3000)
  }
}

// Copy the complete transcript, including history not loaded into the view.
// Every page must come from the same server, profile and chat (requests carry
// the current profile), so a scope change or leaving the view cancels it.
let copyAbort = null
function cancelTranscriptCopy() {
  copyAbort?.abort()
  copyAbort = null
}

async function copyAllRawMessages() {
  cancelTranscriptCopy()
  const abort = new AbortController()
  copyAbort = abort
  const scope = transcriptScope()
  const requestChatId = chatId.value
  const current = () => !abort.signal.aborted && transcriptScope() === scope
  const all = []
  try {
    let before = null
    for (;;) {
      const response = await fetch(`/api/chats/${requestChatId}/items?limit=200${before ? `&before_id=${before}` : ''}`, { signal: abort.signal })
      if (!current()) return
      if (!response.ok) throw new Error('Failed to load chat items')
      const data = await response.json()
      if (!current()) return
      all.push(...data.items)
      const last = data.items[data.items.length - 1]?.id
      // Ids strictly decrease page to page; anything else would loop.
      if (!data.has_more || last == null || (before != null && last >= before)) break
      before = last
    }
  } catch (error) {
    if (!current()) return
    console.error('Error loading the transcript to copy:', error)
    addToast('Failed to copy to clipboard', 'error', 3000)
    return
  } finally {
    if (copyAbort === abort) copyAbort = null
  }
  if (!all.length || !current()) return
  await copyItemsJson(all.reverse())
}
watch(chatId, cancelTranscriptCopy)
watch(getCurrentProfileId, cancelTranscriptCopy)
onDeactivated(cancelTranscriptCopy)
onUnmounted(cancelTranscriptCopy)

// Copy subagent child items to clipboard
async function copyChildItems(parentItemId) {
  const children = getChildItems(parentItemId)
  if (!children.length) return
  const lines = children.map(item => JSON.stringify(stripNulls(item)))
  const text = lines.join('\n')
  const success = await copyToClipboard(text)
  if (success) {
    addToast(`Copied ${children.length} subagent item${children.length !== 1 ? 's' : ''} to clipboard`, 'success', 2000)
  } else {
    addToast('Failed to copy to clipboard', 'error', 3000)
  }
}

// Rename chat (called from control strip)
async function renameChatFromStrip(newName) {
  try {
    const response = await fetch(`/api/chats/${chatId.value}`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        name: newName
      })
    })

    if (!response.ok) throw new Error(await response.text())
    if (response.ok) {
      const updatedChat = await response.json()
      chat.value = updatedChat
    }
  } catch (error) {
    reportActionError("Couldn't rename chat.", error)
  }
}

// Delete chat
function confirmDelete() {
  showDeleteModal.value = true
}

async function deleteChat() {
  showDeleteModal.value = false

  const id = chatId.value
  if (id == null) return
  const projectId = chat.value?.project_id

  try {
    const response = await fetch(`/api/chats/${id}`, { method: 'DELETE' })
    if (!response.ok) throw new Error('delete failed')
  } catch (error) {
    console.error('Error deleting chat:', error)
    addToast('Failed to delete chat', 'error', 5000)
    return
  }

  // Deleted from the dock: it leaves the dock and the screen underneath stays.
  chatDock.undock(id)
  if (!props.docked) {
    if (projectId) {
      router.push({ name: 'project-chats', params: { id: projectId } })
    } else {
      router.push({ name: 'chats' })
    }
  }

  addToast('Deleted 1 chat', 'info', 5000, {
    label: 'Undo',
    onClick: async () => {
      try {
        const response = await fetch(`/api/chats/${id}/restore`, { method: 'POST' })
        if (!response.ok) throw new Error('restore failed')
      } catch (error) {
        console.error('Error restoring chat:', error)
        addToast('Failed to restore chat', 'error', 5000)
      }
    }
  })
}

async function cloneChat() {
  try {
    console.log('Cloning chat:', chatId.value)
    const response = await fetch(`/api/chats/${chatId.value}/clone`, {
      method: 'POST'
    })

    console.log('Clone response status:', response.status)
    if (response.ok) {
      const newChat = await response.json()
      console.log('Cloned chat:', newChat)
      // Open the clone where this one is: small beside it, or full size.
      if (props.docked) chatDock.dock(newChat.id, { open: true })
      else router.push({ name: 'chat', params: { id: newChat.id } })
    } else {
      const errorText = await response.text()
      reportActionError("Couldn't clone chat.", errorText)
    }
  } catch (error) {
    reportActionError("Couldn't clone chat.", error)
  }
}

async function forkChat() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/branch`, {
      method: 'POST'
    })

    if (response.ok) {
      const newChat = await response.json()
      if (props.docked) chatDock.dock(newChat.id, { open: true })
      else router.push({ name: 'chat', params: { id: newChat.id } })
    } else {
      const errorText = await response.text()
      reportActionError("Couldn't fork chat.", errorText)
    }
  } catch (error) {
    reportActionError("Couldn't fork chat.", error)
  }
}

async function branchFromHere(itemId) {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/branch?from_chatitem_id=${itemId}`, {
      method: 'POST'
    })

    if (response.ok) {
      const newChat = await response.json()
      // In the dock, the branch opens small beside its source.
      if (props.docked) chatDock.dock(newChat.id, { open: true })
      else router.push({ name: 'chat', params: { id: newChat.id } })
    } else {
      const errorText = await response.text()
      console.error('Branch failed:', response.status, errorText)
      addToast('Failed to branch chat', 'error', 5000)
    }
  } catch (error) {
    console.error('Error branching chat:', error)
    addToast('Failed to branch chat', 'error', 5000)
  }
}

async function clearChat() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/clear`, {
      method: 'POST'
    })

    if (!response.ok) throw new Error(await response.text())
    if (response.ok) {
      // Clear local items and queue
      items.value = []
      messageQueue.value = []
      serverInvokedSkills.value = { chatId: null, names: [] }
      olderChatMedia.value = { scope: null, items: [], cursor: null, done: false }
      skillsGeneration++
    }
  } catch (error) {
    reportActionError("Couldn't clear chat.", error)
  }
}

// Auto-resize textarea to fit content
function autoResizeTextarea() {
  chatInputBoxRef.value?.autoResize()
}

async function loadBackgroundTasks() {
  const forChat = chatId.value
  try {
    const response = await fetch(`/api/chats/${forChat}/background`)
    if (!response.ok || forChat !== chatId.value) return
    const data = await response.json()
    backgroundTasks.value = Object.fromEntries((data.tasks || []).map((t: BackgroundTask) => [t.id, t]))
  } catch (error) {
    console.warn('Could not load background tasks', error)
  }
}

// Only the newest load applies, so a slow older response can't bring back a
// cancelled timer.
let agentTimersLoad = 0
async function loadAgentTimers() {
  const forChat = chatId.value
  if (forChat == null) return
  const load = ++agentTimersLoad
  try {
    const response = await fetch(`/api/chats/${forChat}/timers`)
    if (!response.ok) return
    const timers = (await response.json()).timers || []
    if (load !== agentTimersLoad || forChat !== chatId.value) return
    agentTimers.value = timers
  } catch (error) {
    console.warn('Could not load timers', error)
  }
}

async function cancelAgentTimer(timerId: string) {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/timers/${timerId}/cancel`, { method: 'POST' })
    if (!response.ok && response.status !== 404) reportActionError("Couldn't cancel it.", await response.text())
  } catch (error) {
    reportActionError("Couldn't cancel it.", error)
  } finally {
    await loadAgentTimers()
    // A new list, even an unchanged one, re-enables the bar's Cancel buttons.
    agentTimers.value = [...agentTimers.value]
  }
}

const agentNotice = item => getItemMetadata(item)?.agent_notice
const agentFrom = item => getItemMetadata(item)?.agent_from

function agentNoticeText(notice) {
  if (notice.status === 'waiting_for_user') return notice.needs_approval ? 'Requested approval' : 'Asked a question'
  return agentTaskStatus(notice)
}

function openAgent(id: number) {
  if (!id || id === chatId.value) return
  if (narrow.value || isCompact.value || !agents.value.some(a => a.child_chat_id === id)) {
    router.push({ name: 'chat', params: { id } })
    return
  }
  artifactStage.close()
  settingsPanelVisible.value = false
  agentPanelId.value = id
}
useBackOverride(() => !!agentPanelId.value, () => { agentPanelId.value = null })
watch([artifactStage.stageOpen, settingsPanelVisible, isCompact], ([stage, settings, compact]) => {
  if (stage || settings || compact) agentPanelId.value = null
})

async function copyChatReference() {
  if (!agentChatId.value) return
  const ref = `@chat:${agentChatId.value}`
  if (await copyToClipboard(ref)) addToast(`Copied ${ref}`, 'success', 2000)
  else addToast(`Chat reference is ${ref}`, 'info')
}

function timerNotice(item) {
  const timer = getItemMetadata(item)?.timer
  if (!timer) return null
  return 'Timer went off'
}

watch(chatId, () => {
  agentTimers.value = []
  loadAgentTimers()
  backgroundTasks.value = {}
  cancelPendingStopAction()
  loadBackgroundTasks()
}, { immediate: true })

watch([chatId, chatLiveScope], ([id]) => {
  consumeStashedRecalls(id)
}, { immediate: true })

const handleWorkspaceLoadedForRecalls = () => {
  consumeStashedRecalls(chatId.value)
}
if (typeof window !== 'undefined') {
  window.addEventListener('workspace-loaded', handleWorkspaceLoadedForRecalls)
}

watch(getCurrentProfileId, cancelPendingStopAction)
onDeactivated(cancelPendingStopAction)
onUnmounted(() => {
  cancelPendingStopAction()
  if (typeof window !== 'undefined') {
    window.removeEventListener('workspace-loaded', handleWorkspaceLoadedForRecalls)
  }
})

async function stopBackgroundTask(taskId: string) {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/background/${taskId}/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    if (!response.ok) reportActionError("Couldn't stop it.", await response.text())
  } catch (error) {
    reportActionError("Couldn't stop it.", error)
  }
}

function compactionNotice(item) {
  const info = getItemMetadata(item)?.compaction || {}
  switch (info.state) {
    case 'running': return { text: 'Compacting context…', running: true }
    case 'failed': return { text: 'Context compaction failed', title: info.error }
    case 'stopped': return { text: 'Context compaction stopped' }
    case 'trimmed': return { text: 'Older messages no longer fit and are left out' }
    default: {
      const sizes = info.pre_tokens && info.post_tokens
        ? ` · ${formatTokenCount(info.pre_tokens)} → ${formatTokenCount(info.post_tokens)} tokens` : ''
      return { text: `Context compacted${sizes}` }
    }
  }
}

function backgroundNotice(item) {
  return backgroundNoticeText(getItemMetadata(item))
}

// Agent control functions
async function stopAgent() {
  const targetChatId = chatId.value
  const targetScope = chatLiveScope()
  if (targetChatId == null) return
  const lookupEpoch = ++stopLookupEpoch
  // Generations in flight can carry on without the turn, so ask first.
  const inProgress = await getForegroundGeneratingCount(targetChatId)
  if (lookupEpoch !== stopLookupEpoch || chatId.value !== targetChatId || chatLiveScope() !== targetScope) return
  if (inProgress > 0) {
    pendingStopAction.value = { chatId: targetChatId, scope: targetScope }
    stopGeneratingCount.value = inProgress
    return
  }
  await sendStop(false, targetChatId, targetScope)
}

function cancelPendingStopAction() {
  stopLookupEpoch += 1
  pendingStopAction.value = null
  stopGeneratingCount.value = 0
}

async function handleStopGeneratingChoice(keepGenerating: boolean) {
  const action = pendingStopAction.value
  pendingStopAction.value = null
  stopGeneratingCount.value = 0
  if (!action) return
  if (action.chatId !== chatId.value || action.scope !== chatLiveScope()) return
  await sendStop(keepGenerating, action.chatId, action.scope)
}

async function sendStop(
  keepGenerating: boolean,
  targetChatId: number | string | null = chatId.value,
  targetScope = chatLiveScope(),
) {
  if (targetChatId == null) return
  const sameChat = () => targetChatId === chatId.value && targetScope === chatLiveScope()
  // Pending messages are held on the server across Stop and go out with the
  // next message.
  try {
    // Suppress stale items from in-flight operations until agent responds to stop
    if (sameChat()) suppressingPostStop.value = true
    const response = await fetch(`/api/chats/${targetChatId}/stop`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ keep_generating: keepGenerating }),
    })
    if (!response.ok) {
      reportActionError("Couldn't stop.", await response.text())
      if (sameChat()) suppressingPostStop.value = false
    }
    // suppressingPostStop is cleared when the agent's response arrives (chat_item_created handler)
  } catch (error) {
    reportActionError("Couldn't stop.", error)
    if (sameChat()) suppressingPostStop.value = false
  }
}

async function interruptPendingHITLRequest() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/abort`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })

    if (!response.ok) {
      reportActionError("Couldn't stop.", await response.text())
      return false
    }

    agentRunning.value = false
    agentPlanning.value = false
    agentPaused.value = false
    runningNodes.value = []
    return true
  } catch (error) {
    reportActionError("Couldn't stop.", error)
    return false
  }
}

async function cancelAgent() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/abort`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })
    if (response.ok) {
      agentRunning.value = false
      agentPlanning.value = false
      agentPaused.value = false
      runningNodes.value = []
      return true
    } else {
      reportActionError("Couldn't stop.", await response.text())
    }
  } catch (error) {
    reportActionError("Couldn't stop.", error)
  }
  return false
}

async function rerunPlan() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/rerun`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })
    if (response.ok) {
      agentRunning.value = true
      agentPaused.value = false
    } else {
      reportActionError("Couldn't rerun plan.", await response.text())
    }
  } catch (error) {
    reportActionError("Couldn't rerun plan.", error)
  }
}

function togglePause() {
  if (agentPaused.value) {
    resumeAgent()
  } else {
    pauseAgent()
  }
}

function toggleView() {
  viewMode.value = viewMode.value === 'chat' ? 'raw' : 'chat'
  focusedItemId.value = null // Clear focus when toggling
  // Fetch debug messages and traces when switching to raw view
  if (viewMode.value === 'raw') {
    fetchDebugMessages()
    fetchTraces()
  }
}

// While the artifact stage slides in or out it is taken out of the flex flow
// and pinned to the right edge at its final size, so the chat column's
// flex-grow transition (same duration) is the only thing moving the layout:
// the chat is squeezed as the panel arrives and released as it leaves.
const STAGE_HANDLE_WIDTH = 4  // the w-1 resize handle stays in flow
// Drives the chat column's pinned/free state. Flipped from the transition
// hooks rather than bound to stageOpen directly so the chat's squeeze starts on
// the same frame as the stage's slide (Vue applies enter-to/leave-to a frame
// after the hooks run).
const stageSqueezesChat = ref(artifactStage.stageOpen.value)
// Vue applies enter-to/leave-to on the second animation frame after the hook
// (its nextFrame is a double rAF); start the chat's squeeze on the same frame.
function onTransitionFrame(fn) {
  requestAnimationFrame(() => requestAnimationFrame(fn))
}
watch(artifactStage.stageOpen, (open) => {
  // Fallback for paths that skip the transition (compact overlay, initial
  // render, embedded): keep the flag in sync without animation coupling.
  if (isCompact.value || props.embedded) stageSqueezesChat.value = open
})
function pinStage(el, width) {
  el.style.position = 'absolute'
  el.style.top = `${el.offsetTop}px`
  el.style.right = '0'
  el.style.width = `${width}px`
  el.style.height = `${el.parentElement.clientHeight}px`
}
// `enter` (not `before-enter`): the element must already be in the DOM so its
// parent's width is known. Arity 1 keeps Vue on CSS transition timing.
function freezeStageForEnter(el) {
  if (isCompact.value || !el.parentElement) { stageSqueezesChat.value = true; return }
  pinStage(el, Math.max(PANEL_MIN_WIDTH, el.parentElement.clientWidth - artifactStage.width.value - STAGE_HANDLE_WIDTH))
  onTransitionFrame(() => { stageSqueezesChat.value = true })
}
function freezeStageForLeave(el) {
  if (isCompact.value || !el.parentElement) { stageSqueezesChat.value = false; return }
  pinStage(el, el.offsetWidth)
  onTransitionFrame(() => { stageSqueezesChat.value = false })
}
function unfreezeStage(el) {
  stageSqueezesChat.value = true
  for (const prop of ['position', 'top', 'right', 'width', 'height']) el.style.removeProperty(prop)
}

function toggleSettingsPanel() {
  settingsPanelVisible.value = !settingsPanelVisible.value
  localStorage.setItem(_chatSettingsKey, String(settingsPanelVisible.value))
}

async function openCloudDashboard() {
  const url = cloudBaseUrl.value + '/link/dashboard'
  if (isDesktop()) {
    const { desktop } = await import('../desktop')
    await desktop.openExternal(url)
  } else {
    window.open(url, '_blank')
  }
}

// When auth state changes, refresh models and clean up stale CTA errors, then retry
watch(isAuthenticated, async (authed) => {
  if (authed) {
    // Check if the chat ended with an LLM setup error — if so, replay the last user message
    const lastItem = items.value[items.value.length - 1]
    const hasLLMError = lastItem?.item_type === 'error' && isLLMSetupError(lastItem)
    const lastUserMessage = hasLLMError
      ? [...items.value].reverse().find(item => item.item_type === 'user_message' && item.message_text)
      : null

    clearLLMNotConfiguredErrors()
    invalidateModelCache()
    await fetchAvailableModels(chat.value?.project_id, true)

    if (lastUserMessage) {
      await nextTick()
      replayFromHere(lastUserMessage)
    }
  }
})

async function openAddBalance() {
  const url = cloudBaseUrl.value + '/link/addcredits'
  if (isDesktop()) {
    const { desktop } = await import('../desktop')
    await desktop.openExternal(url)
  } else {
    window.open(url, '_blank')
  }
}

const accountRefreshing = ref(false)

async function refreshAccountAndRetry() {
  accountRefreshing.value = true
  try {
    const { fetchCloudAccount } = useCloudAccount()
    await fetchCloudAccount()
    addToast({ type: 'info', message: 'Account refreshed. Try sending your message again.' })
  } catch (error) {
    addToast({ type: 'error', message: 'Could not refresh account info.' })
  } finally {
    accountRefreshing.value = false
  }
}

function openAISettings() {
  // Dispatch a custom event that App.vue can listen for to open the settings modal
  window.dispatchEvent(new CustomEvent('open-settings', { detail: 'ai-services' }))
}

function toggleRawPlan(itemId) {
  if (rawPlanItemIds.has(itemId)) {
    rawPlanItemIds.delete(itemId)
  } else {
    rawPlanItemIds.add(itemId)
  }
}

function showDebugForItem(itemId) {
  focusedItemId.value = itemId
  viewMode.value = 'raw'
  fetchDebugMessages()
  fetchTraces()
  // Scroll to the focused item after Vue updates the DOM
  nextTick(() => {
    const element = document.querySelector(`[data-item-id="${itemId}"]`)
    if (element) {
      element.scrollIntoView({ behavior: 'smooth', block: 'center' })
      // Add a brief highlight effect
      element.classList.add('ring-2', 'ring-purple-500')
      setTimeout(() => {
        element.classList.remove('ring-2', 'ring-purple-500')
      }, 2000)
    }
  })
}

async function fetchDebugMessages() {
  debugLoading.value = true
  debugMessages.value = null
  debugSystemPrompt.value = null
  debugAgentVersion.value = null
  try {
    const response = await fetch(`/api/chats/${chatId.value}/debug-messages`, {
      headers: { 'X-Profile-ID': getCurrentProfileId() }
    })
    if (response.ok) {
      const data = await response.json()
      debugMessages.value = data
      debugSystemPrompt.value = data.system_prompt || null
      debugAgentVersion.value = data.agent_version || null
    }
  } catch (error) {
    console.error('Failed to fetch debug messages:', error)
  } finally {
    debugLoading.value = false
  }
}

function copySystemPrompt() {
  if (debugSystemPrompt.value) {
    copyToClipboard(debugSystemPrompt.value)
    addToast('System prompt copied to clipboard', 'success')
  }
}

async function fetchTraces() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/traces`, {
      headers: { 'X-Profile-ID': getCurrentProfileId() }
    })
    if (response.ok) {
      const data = await response.json()
      chatTraces.value = data.items || []
    }
  } catch (error) {
    console.error('Failed to fetch traces:', error)
  }
}

// Find trace for an item based on type and timestamp proximity
function getTraceForItem(item) {
  if (!chatTraces.value.length) return null

  const itemTime = new Date(item.created_at).getTime()

  // For system items with plan data (has nodes array), look for main_agent trace
  if (item.item_type === 'system' && item.item_metadata) {
    try {
      const metadata = typeof item.item_metadata === 'string'
        ? JSON.parse(item.item_metadata)
        : item.item_metadata
      if (metadata && metadata.nodes && Array.isArray(metadata.nodes)) {
        // Find closest main_agent trace before this item
        const mainAgentTraces = chatTraces.value
          .filter(t => t.trace_type === 'main_agent')
          .filter(t => new Date(t.created_at).getTime() <= itemTime + 5000) // Within 5s after
          .sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime())
        return mainAgentTraces[0] || null
      }
    } catch (e) {}
  }

  // For tool_call items with craft_prompts, look for prompt_craft trace
  if (item.item_type === 'tool_call' && item.tool_name === 'craft_prompts') {
    const craftTraces = chatTraces.value
      .filter(t => t.trace_type === 'prompt_craft')
      .filter(t => {
        const traceTime = new Date(t.created_at).getTime()
        return Math.abs(traceTime - itemTime) < 10000 // Within 10s
      })
      .sort((a, b) => Math.abs(new Date(a.created_at).getTime() - itemTime) - Math.abs(new Date(b.created_at).getTime() - itemTime))
    return craftTraces[0] || null
  }

  // For tool_result items from craft_prompts
  if (item.item_type === 'tool_result' && item.tool_name === 'craft_prompts') {
    const craftTraces = chatTraces.value
      .filter(t => t.trace_type === 'prompt_craft')
      .filter(t => {
        const traceTime = new Date(t.created_at).getTime()
        return Math.abs(traceTime - itemTime) < 10000
      })
      .sort((a, b) => Math.abs(new Date(a.created_at).getTime() - itemTime) - Math.abs(new Date(b.created_at).getTime() - itemTime))
    return craftTraces[0] || null
  }

  // For resolve_reference tool calls/results
  if ((item.item_type === 'tool_call' || item.item_type === 'tool_result') && item.tool_name === 'resolve_reference') {
    const refTraces = chatTraces.value
      .filter(t => t.trace_type === 'resolve_reference')
      .filter(t => {
        const traceTime = new Date(t.created_at).getTime()
        return Math.abs(traceTime - itemTime) < 10000
      })
      .sort((a, b) => Math.abs(new Date(a.created_at).getTime() - itemTime) - Math.abs(new Date(b.created_at).getTime() - itemTime))
    return refTraces[0] || null
  }

  // For delegate tool calls, traces are linked by tool_call_id = parent item id
  if (item.item_type === 'tool_call' && item.tool_name === 'delegate') {
    return { type: 'delegate', parentItemId: item.id }
  }

  return null
}

// Check if item has an associated trace
function hasTraceForItem(item) {
  return getTraceForItem(item) !== null
}

function openTraceForItem(item) {
  // For plan items, show traces scoped to this plan's ID
  if (item.item_type === 'system' && item.item_metadata) {
    try {
      const metadata = typeof item.item_metadata === 'string'
        ? JSON.parse(item.item_metadata)
        : item.item_metadata
      if (metadata && metadata.nodes && Array.isArray(metadata.nodes)) {
        // Extract plan ID from metadata (stored as "id" in plan.to_dict())
        const planId = metadata.id
        // Open trace list filtered by plan_id
        selectedTraceId.value = null
        tracePlanId.value = planId || null
        showTraceModal.value = true
        return
      }
    } catch (e) {}
  }

  // For other items (tool calls), go directly to the matching trace
  const trace = getTraceForItem(item)
  if (trace) {
    // Delegate traces: open list filtered by tool_call_id
    if (trace.type === 'delegate') {
      selectedTraceId.value = null
      tracePlanId.value = null
      traceToolCallId.value = String(trace.parentItemId)
      showTraceModal.value = true
      return
    }
    selectedTraceId.value = trace.id
    tracePlanId.value = null
    traceToolCallId.value = null
    showTraceModal.value = true
  }
}

// Context limit for this chat's model: the window the harness last reported
// (Claude Code, Antigravity and Stimma's own loop each say what they enforce),
// else the model catalog (auto resolves to its concrete model), else 128k.
const contextLimit = computed(() => {
  return llmUsage.value?.context_window
    || getResolvedModel(runChatSlug.value)?.max_context_tokens || 131072
})

const tokenUsagePercent = computed(() => {
  const ctx = llmUsage.value?.context_tokens
  if (!ctx) return 0
  return Math.min(100, (ctx / contextLimit.value) * 100)
})

function formatTokenCount(n) {
  if (!n) return '0'
  if (n >= 1000) return (n / 1000).toFixed(1) + 'k'
  return String(n)
}

// Dev mode: compute session token totals from loaded chat items
const sessionTokenTotals = computed(() => {
  const totals = { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, reasoning_tokens: 0, cache_creation_input_tokens: 0, cache_read_input_tokens: 0, model: '', turns: 0, total_llm_seconds: 0, avg_tps: 0 }
  if (!items.value) return totals
  for (const item of items.value) {
    const usage = item.item_metadata?.llm_usage
    if (usage) {
      totals.prompt_tokens += usage.prompt_tokens || 0
      totals.completion_tokens += usage.completion_tokens || 0
      totals.total_tokens += usage.total_tokens || 0
      totals.reasoning_tokens += usage.reasoning_tokens || 0
      totals.cache_creation_input_tokens += usage.cache_creation_input_tokens || 0
      totals.cache_read_input_tokens += usage.cache_read_input_tokens || 0
      totals.total_llm_seconds += usage.elapsed_seconds || 0
      totals.model = usage.model || totals.model
      totals.turns++
    }
  }
  // Prefer live WebSocket data when available (more up-to-date during agent runs,
  // and covers turns where no text item was persisted with usage metadata)
  if (llmUsage.value) {
    totals.model = llmUsage.value.model || totals.model
    // If no items have persisted usage yet, use live WebSocket data
    if (totals.turns === 0) {
      totals.prompt_tokens = llmUsage.value.prompt_tokens || 0
      totals.completion_tokens = llmUsage.value.completion_tokens || 0
      totals.total_tokens = llmUsage.value.total_tokens || 0
      totals.reasoning_tokens = llmUsage.value.reasoning_tokens || 0
      totals.cache_creation_input_tokens = llmUsage.value.cache_creation_input_tokens || 0
      totals.cache_read_input_tokens = llmUsage.value.cache_read_input_tokens || 0
      totals.total_llm_seconds = llmUsage.value.cumulative_llm_seconds || 0
      if (totals.prompt_tokens || totals.completion_tokens) totals.turns = 1
    }
  }
  // Weighted average: total completion tokens / total LLM wall-clock time
  if (totals.total_llm_seconds > 0) {
    totals.avg_tps = totals.completion_tokens / totals.total_llm_seconds
  }
  return totals
})

function getContextSummary() {
  if (!debugMessages.value?.messages) return ''

  // Count messages by role
  const counts = { system: 0, user: 0, assistant: 0, tool: 0 }
  let toolCalls = 0
  let totalChars = 0

  for (const msg of debugMessages.value.messages) {
    if (msg.role in counts) {
      counts[msg.role]++
    }
    if (msg.tool_calls) {
      toolCalls += msg.tool_calls.length
    }
    if (msg.content) {
      if (typeof msg.content === 'string') {
        totalChars += msg.content.length
      } else if (Array.isArray(msg.content)) {
        // Multimodal content — estimate image blocks as ~85 tokens (low) or ~765 tokens (high)
        // instead of counting the base64 string characters
        for (const block of msg.content) {
          if (block.type === 'text') {
            totalChars += (block.text || '').length
          } else if (block.type === 'image_url') {
            totalChars += 340 // ~85 tokens * 4 chars/token
          }
        }
      } else {
        totalChars += JSON.stringify(msg.content).length
      }
    }
  }

  const estTokens = Math.round(totalChars / 4)
  let summary = `${debugMessages.value.messages.length} msgs (${counts.user}u ${counts.assistant}a ${counts.tool}t ${toolCalls}tc)`
  summary += ` · ~${formatTokenCount(estTokens)} tokens est`
  if (llmUsage.value?.prompt_tokens) {
    summary += ` · ${formatTokenCount(llmUsage.value.prompt_tokens)} actual`
  }
  return summary
}

async function abortPlan() {
  try {
    const response = await fetch(`/api/chats/${chatId.value}/abort`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': getCurrentProfileId()
      }
    })

    if (!response.ok) {
      throw new Error(await response.text())
    }
  } catch (error) {
    reportActionError("Couldn't stop.", error)
  }
}

async function updateParameter(name, value) {
  try {
    // Get current generation settings
    const genSettings = chat.value?.generation_settings || { parameters: {}, locked: [] }
    const params = genSettings.parameters || {}

    // Update the parameter
    params[name] = value
    genSettings.parameters = params

    const response = await fetch(`/api/chats/${chatId.value}`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        generation_settings: JSON.stringify(genSettings)
      })
    })

    if (!response.ok) {
      throw new Error('Failed to update parameter')
    }

    // Update local chat object
    const updatedChat = await response.json()
    chat.value = updatedChat
  } catch (error) {
    reportActionError("Couldn't save parameter.", error)
  }
}

async function updateSetting(name, value) {
  try {
    // Get current generation settings
    const genSettings = chat.value?.generation_settings || { parameters: {}, locked: [] }

    // Update the setting
    if (name === 'loras') {
      genSettings.loras = value
    } else if (name === 'generator') {
      genSettings.generator = value
    } else if (name === 'model') {
      genSettings.model = value
    } else if (name === 'output_folder') {
      genSettings.output_folder = value
    }

    const response = await fetch(`/api/chats/${chatId.value}`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        generation_settings: JSON.stringify(genSettings)
      })
    })

    if (!response.ok) {
      throw new Error('Failed to update setting')
    }

    // Update local chat object
    const updatedChat = await response.json()
    chat.value = updatedChat
  } catch (error) {
    reportActionError("Couldn't save setting.", error)
  }
}

async function toggleLock(param) {
  try {
    // Get current generation settings
    const genSettings = chat.value?.generation_settings || { parameters: {}, locked: [] }
    const locked = genSettings.locked || []

    // Toggle lock status
    if (param === 'resolution') {
      // Toggle both width and height
      const hasWidthLock = locked.includes('width')
      const hasHeightLock = locked.includes('height')

      if (hasWidthLock || hasHeightLock) {
        // Unlock both
        genSettings.locked = locked.filter(p => p !== 'width' && p !== 'height')
      } else {
        // Lock both
        genSettings.locked = [...locked, 'width', 'height']
      }
    } else {
      // Toggle single parameter
      if (locked.includes(param)) {
        genSettings.locked = locked.filter(p => p !== param)
      } else {
        genSettings.locked = [...locked, param]
      }
    }

    const response = await fetch(`/api/chats/${chatId.value}`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        generation_settings: JSON.stringify(genSettings)
      })
    })

    if (!response.ok) {
      throw new Error('Failed to toggle lock')
    }

    // Update local chat object
    const updatedChat = await response.json()
    chat.value = updatedChat
  } catch (error) {
    reportActionError("Couldn't save lock.", error)
  }
}

// Whether the transcript follows new activity. Anywhere the reader leaves it
// but the end stops it, however much arrives below; coming back to the end
// starts it again. It is remembered rather than measured when something
// arrives: a growing reply also puts distance below someone who never scrolled.
let following = true
let lastScrollTop = 0
let followedTo = -1 // where scrollToBottom put it: that scroll isn't the reader's
let openedAt = -Infinity // the last click in it: what grows right after is what it opened
const belowTranscript = (el) => el.scrollHeight - el.scrollTop - el.clientHeight
function onTranscriptScroll() {
  const el = messagesContainer.value
  if (!el?.clientHeight) return
  if (el.scrollTop !== followedTo) {
    // Scrolling up lets go almost at once; coming down only has to get close.
    following = belowTranscript(el) <= (el.scrollTop < lastScrollTop ? 16 : 80)
    followedTo = -1
  }
  lastScrollTop = el.scrollTop
}
// Opening something long (an activity group, a code block) is reading too.
// Bound in the capture phase, to measure before the click opens it.
function onTranscriptClick() {
  const el = messagesContainer.value
  if (!el || !following) return
  const before = belowTranscript(el)
  openedAt = performance.now()
  // Measured once it has finished opening (180ms).
  setTimeout(() => {
    if (el === messagesContainer.value && belowTranscript(el) > Math.max(before, 0) + 80) following = false
  }, 250)
}

// Scroll to bottom of messages
function scrollToBottom() {
  following = true
  if (messagesContainer.value) {
    // Use smooth scroll for better UX, but fall back to instant for initial load
    messagesContainer.value.scrollTo({
      top: messagesContainer.value.scrollHeight,
      behavior: 'instant'
    })
    followedTo = messagesContainer.value.scrollTop
  }
}

// The transcript shares its height with the composer, the strips on it and the
// phone's keyboard. Someone reading the newest message keeps it in view as
// those come and go.
// So does someone whose newest message moves down because what is above it
// grew: pictures that arrive, or the column narrowed by the side panel opening.
let transcriptHeight = 0
let columnSize = { width: 0, height: 0 }
const transcriptColumn = ref(null)
const transcriptResize = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => {
  const el = messagesContainer.value
  if (!el?.clientHeight) return
  const squeezed = transcriptHeight > el.clientHeight
  transcriptHeight = el.clientHeight
  const { offsetWidth: width = 0, offsetHeight: height = 0 } = transcriptColumn.value || {}
  const grown = columnSize.height > 0 && height > columnSize.height && (width !== columnSize.width || performance.now() - openedAt > 300)
  columnSize = { width, height }
  if ((squeezed || grown) && following) scrollToBottom()
})
watch([messagesContainer, transcriptColumn], ([el, column]) => {
  transcriptResize?.disconnect()
  transcriptHeight = 0
  columnSize = { width: 0, height: 0 }
  if (el) transcriptResize?.observe(el)
  if (column) transcriptResize?.observe(column)
}, { flush: 'post' })
onUnmounted(() => transcriptResize?.disconnect())

// Set up WebSocket event subscriptions for real-time updates
// Uses the shared singleton WebSocket composable (profile filtering is handled by the composable)
function setupWebSocketSubscriptions() {
  // Clean up any existing subscriptions first
  cleanupWebSocketSubscriptions()

  // The staged artifact renamed or given a new version elsewhere (an element's
  // viewer edits, a restore from the library): the panel follows.
  wsUnsubscribes.push(onWsEvent('asset_current_revision_changed', (data) => {
    const id = Number(data?.asset_id ?? data?.asset?.asset_id ?? data?.asset?.id)
    if (id) artifactStage.refreshAsset(id)
  }))
  wsUnsubscribes.push(onWsEvent('assets_updated', (data) => {
    if (!data?.fields?.includes('title')) return
    for (const id of data.asset_ids || []) artifactStage.refreshAsset(Number(id))
  }))

  // chat_item_created - new items added to chat
  wsUnsubscribes.push(onWsEvent('chat_item_created', (data) => {
    if (data.chat_id !== chatId.value) return
    const newItem = data.item
    const metadata = typeof newItem.item_metadata === 'string'
      ? JSON.parse(newItem.item_metadata || '{}')
      : (newItem.item_metadata || {})

    // A steered or queued message has been materialized into the transcript;
    // remove it locally right away (authoritative chat_queue_updated follows).
    const deliveredInputId = metadata.steer_id || metadata.queued_input_id
    if (deliveredInputId) {
      messageQueue.value = messageQueue.value.filter(msg => msg.id !== deliveredInputId)
      optimisticSteers.value = optimisticSteers.value.filter(o => o.item.id !== deliveredInputId)
    }

    // Handle stop event (the stop marker from the backend) or a brand new
    // user message (e.g., from restart/send): clear post-stop suppression.
    if (metadata.stop_event || newItem.item_type === 'user_message') {
      suppressingPostStop.value = false
    }

    // Suppress stale items from in-flight operations after stop (but allow the stop marker and agent response)
    if (suppressingPostStop.value && !metadata.stop_event) {
      console.log('Suppressing post-stop item:', newItem.item_type, newItem.id)
      return
    }

    // Check if item already exists (avoid duplicates)
    const existingIndex = items.value.findIndex(item => item.id === newItem.id)
    if (existingIndex === -1) {
      noteLiveChange(newItem.id, newItem)
      // Insert in correct position by ID to maintain chronological order
      const insertIdx = items.value.findIndex(item => item.id > newItem.id)
      if (insertIdx === -1) {
        items.value.push(newItem)
      } else {
        items.value.splice(insertIdx, 0, newItem)
      }
      if (newItem.item_type === 'hitl_request' && isActiveHITLRequest(newItem)) {
        agentRunning.value = false
        agentPlanning.value = false
        agentPaused.value = true
        runningNodes.value = []
      }
      if (newItem.item_type === 'hitl_response') {
        agentPaused.value = false
      }
      if (viewMode.value !== 'raw') {
        nextTick(() => {
          if (following) scrollToBottom()
        })
      }
    }
  }))

  // chat_item_updated - existing items modified
  wsUnsubscribes.push(onWsEvent('chat_item_updated', (data) => {
    if (data.chat_id !== chatId.value) return
    const updatedItem = data.item
    // Journal it even when not loaded yet: a pending resync may be about to
    // insert an older copy of this item.
    noteLiveChange(updatedItem.id, updatedItem)
    const index = items.value.findIndex(item => item.id === updatedItem.id)
    if (index !== -1) {
      items.value[index] = updatedItem
    }
  }))

  // Authoritative server-side queue snapshot (keeps all tabs/devices in sync).
  wsUnsubscribes.push(onWsEvent('chat_queue_updated', (data) => {
    if (data.chat_id !== chatId.value) return
    const scope = chatLiveScope()
    const items: QueuedMessage[] = Array.isArray(data.items) ? data.items : []
    const applied = applyQueueSnapshot(data.chat_id, scope, items, {
      version: data.queue_version,
      fromWs: true,
    })
    const draftKey = makeStorageKey('chat', data.chat_id, 'draft')
    const confirmed = (
      typeof data.recalled_id === 'string' && data.recalled_id
        ? confirmRecalledId(draftKey, data.recalled_id, data.recall_token)
        : false
    )
    if (applied || confirmed) {
      consumeStashedRecalls(data.chat_id)
    }
    if (applied) {
      const pending = pendingRecallIds(draftKey)
      if (pending.length > 0) {
        const liveIds = new Set(items.map(item => item.id))
        if (pending.some(id => !liveIds.has(id))) {
          void loadQueue(data.chat_id, scope)
        }
      }
    }
  }))

  // Steers the server held for turns that were deleted: they will never be delivered.
  wsUnsubscribes.push(onWsEvent('chat_steers_dropped', (data) => {
    if (data.chat_id !== chatId.value) return
    const dropped = new Set(data.steer_ids || [])
    messageQueue.value = messageQueue.value.filter(msg => !dropped.has(msg.id))
    optimisticSteers.value = optimisticSteers.value.filter(o => !dropped.has(o.item.id))
  }))

  // chat_item_deleted - items removed (e.g., empty thinking-only messages)
  wsUnsubscribes.push(onWsEvent('chat_item_deleted', (data) => {
    if (data.chat_id !== chatId.value) return
    const deletedId = data.item_id
    noteLiveChange(deletedId, null)
    items.value = items.value.filter(item => item.id !== deletedId)
    if (olderChatMedia.value.items.some(item => item.id === deletedId)) {
      olderChatMedia.value = { ...olderChatMedia.value, items: olderChatMedia.value.items.filter(item => item.id !== deletedId) }
    }
    refreshInvokedSkills()
  }))

  // chat_updated - chat details changed (e.g., auto-naming, settings)
  wsUnsubscribes.push(onWsEvent('chat_updated', (data) => {
    if (data.chat_id !== chatId.value) return
    chat.value = data.chat
    // If settings changed, we could refresh tool parameters here if needed
    if (data.settings_changed) {
      console.log('Chat settings updated via WebSocket')
    }
  }))

  // A model switch repointed this chat on the server: follow it here at once,
  // before the catalog refresh drops the old model and recovery could see it.
  wsUnsubscribes.push(onWsEvent('llm_providers_updated', (data) => {
    const next = replacementFor(chat.value?.model_slug, data?.replaces)
    if (!next) return
    chat.value.model_slug = next
    // The server kept or dropped the pinned effort for the new model.
    adoptSavedChatModel().catch(err => console.warn('Failed to read switched chat model:', err))
  }))

  // Background work: status while it runs, and when it ends.
  const onBackgroundTask = (data) => {
    if (data.chat_id !== chatId.value || !data.task) return
    backgroundTasks.value = { ...backgroundTasks.value, [data.task.id]: data.task }
  }
  wsUnsubscribes.push(onWsEvent('background_task_updated', onBackgroundTask))
  wsUnsubscribes.push(onWsEvent('background_task_finished', onBackgroundTask))
  wsUnsubscribes.push(onWsEvent('agent_timers_changed', (data) => {
    if (data.chat_id === chatId.value) loadAgentTimers()
  }))

  // agent_started - agent began processing
  wsUnsubscribes.push(onWsEvent('agent_started', (data) => {
    if (data.chat_id !== chatId.value) return
    agentRunning.value = true
    agentPlanning.value = false
    agentPaused.value = false
    nodeStates.value = {} // Clear node states for fresh execution tracking
  }))

  // agent_planning - agent is creating a plan
  wsUnsubscribes.push(onWsEvent('agent_planning', (data) => {
    if (data.chat_id !== chatId.value) return
    agentPlanning.value = true
  }))

  // agent_executing - plan created, now executing
  wsUnsubscribes.push(onWsEvent('agent_executing', (data) => {
    if (data.chat_id !== chatId.value) return
    agentPlanning.value = false
  }))

  // agent_node_progress - node execution progress updates
  wsUnsubscribes.push(onWsEvent('agent_node_progress', (data) => {
    if (data.chat_id !== chatId.value) return
    const { node_id, event, node_type, tool_name, display_name, display_name_active } = data
    if (event === 'started') {
      runningNodes.value = [...runningNodes.value.filter(n => n.node_id !== node_id), { node_id, node_type, tool_name, display_name, display_name_active }]
      nodeStates.value = {
        ...nodeStates.value,
        [node_id]: { status: 'running', display_name, display_name_active }
      }
    } else if (event === 'completed') {
      runningNodes.value = runningNodes.value.filter(n => n.node_id !== node_id)
      // Include output metadata for tools that return analysis results
      const output = data.result_metadata ? { metadata: data.result_metadata } : null
      nodeStates.value = {
        ...nodeStates.value,
        [node_id]: { status: 'completed', display_name, output }
      }
    } else if (event === 'failed') {
      runningNodes.value = runningNodes.value.filter(n => n.node_id !== node_id)
      nodeStates.value = {
        ...nodeStates.value,
        [node_id]: { status: 'failed', display_name }
      }
    } else if (event === 'progress') {
      // Update running node with progress info (e.g., "3/9")
      runningNodes.value = runningNodes.value.map(n =>
        n.node_id === node_id ? { ...n, current: data.current, total: data.total } : n
      )
    }
  }))

  // agent_stopped - agent finished (covers all stop reasons: completed, error, cancelled, paused)
  wsUnsubscribes.push(onWsEvent('agent_stopped', (data) => {
    if (data.chat_id !== chatId.value) return
    const { reason, error } = data
    console.log(`Agent stopped: reason=${reason}`, error ? `error=${error}` : '')

    agentRunning.value = false
    agentPlanning.value = false
    runningNodes.value = []

    // Handle paused state separately (agent can be resumed)
    if (reason === 'paused') {
      agentPaused.value = true
    } else {
      agentPaused.value = false
    }
  }))

  // agent_paused - agent was paused (legacy, now handled by agent_stopped with reason=paused)
  wsUnsubscribes.push(onWsEvent('agent_paused', (data) => {
    if (data.chat_id !== chatId.value) return
    console.log('Agent paused confirmed')
    agentRunning.value = false
    agentPaused.value = true
  }))

  // plan_status_changed - plan status updated
  wsUnsubscribes.push(onWsEvent('plan_status_changed', (data) => {
    if (data.chat_id !== chatId.value) return
    const { status, manually_paused } = data
    console.log('Plan status changed:', status, 'manually_paused:', manually_paused)

    // Find the most recent plan item and update its status
    for (let i = items.value.length - 1; i >= 0; i--) {
      const item = items.value[i]
      if (item.item_type === 'system' && hasPlanData(item)) {
        try {
          const planData = typeof item.item_metadata === 'string'
            ? JSON.parse(item.item_metadata)
            : item.item_metadata
          planData.status = status
          if (planData.variables) {
            planData.variables._manually_paused = manually_paused
          } else {
            planData.variables = { _manually_paused: manually_paused }
          }
          items.value[i] = {
            ...item,
            item_metadata: JSON.stringify(planData)
          }
          noteLiveChange(item.id, items.value[i])
        } catch (e) {
          console.error('Error updating plan status:', e)
        }
        break
      }
    }
  }))

  // plan_node_updated - a specific plan node was updated (e.g., tool changed)
  wsUnsubscribes.push(onWsEvent('plan_node_updated', (data) => {
    if (data.chat_id !== chatId.value) return
    const { node_id, node } = data
    console.log('Plan node updated:', node_id, node)

    // Find the most recent plan item and update the node
    for (let i = items.value.length - 1; i >= 0; i--) {
      const item = items.value[i]
      if (item.item_type === 'system' && hasPlanData(item)) {
        try {
          const planData = typeof item.item_metadata === 'string'
            ? JSON.parse(item.item_metadata)
            : item.item_metadata
          // Find and update the node
          if (planData.nodes) {
            const nodeIndex = planData.nodes.findIndex((n: any) => n.id === node_id)
            if (nodeIndex >= 0) {
              planData.nodes[nodeIndex] = node
              items.value[i] = {
                ...item,
                item_metadata: JSON.stringify(planData)
              }
              noteLiveChange(item.id, items.value[i])
              console.log('Updated node in plan:', node_id)
            }
          }
        } catch (e) {
          console.error('Error updating plan node:', e)
        }
        break
      }
    }
  }))

  // media_permanently_deleted - media was permanently deleted (from any client)
  wsUnsubscribes.push(onWsEvent('media_permanently_deleted', (data) => {
    const mediaIds = data.media_ids || (data.media_id ? [data.media_id] : [])
    for (const mediaId of mediaIds) {
      handleMediaPermanentDelete(mediaId)
    }
    void loadQueue()
  }))

  // media_deleted - media was trashed (soft-deleted)
  wsUnsubscribes.push(onWsEvent('media_deleted', (data) => {
    const mediaId = data.media_id
    if (!mediaId) return
    handleMediaTrashed(mediaId)
  }))

  // media_bulk_deleted - multiple media items were trashed
  wsUnsubscribes.push(onWsEvent('media_bulk_deleted', (data) => {
    const mediaIds = data.media_ids || []
    for (const mediaId of mediaIds) {
      handleMediaTrashed(mediaId)
    }
  }))

  // llm_usage - token usage stats from LLM calls
  wsUnsubscribes.push(onWsEvent('llm_usage', (data) => {
    // Every chat's usage reaches every client (hidden ones too): only this chat's counts.
    if (data?.chat_id != null && data.chat_id !== chatId.value) return
    llmUsage.value = data
  }))

  // Socket dropped and came back: broadcasts from the gap are gone for good,
  // so reconcile the transcript and agent state with the backend. (Also fires
  // on first connect, where resyncItems no-ops behind the loading guard.)
  // The read is returned so optional reconnect work waits for the transcript.
  wsUnsubscribes.push(onWsEvent('websocket_reconnected', () => {
    const transcript = resyncItems()
    syncAgentStatus()
    loadAgentTimers()
    return transcript
  }))
}

// Clean up WebSocket subscriptions
function cleanupWebSocketSubscriptions() {
  wsUnsubscribes.forEach(unsub => unsub())
  wsUnsubscribes.length = 0
}

// Attach any media handed off for this chat (drag-drop / "Send to Chat").
// One-shot consumption from the store — see usePendingMedia for why this isn't
// a URL query param.
function checkPendingMedia() {
  const ids = consumePendingMedia('chat', chatId.value)
  if (!ids) return
  for (const id of ids) {
    addAttachmentFromMediaId(id)
  }
}

// Check for initial message from Home screen. Mount and KeepAlive activation
// both call this before the query clears, so the consumer sends it once.
const consumeInitialMessage = createInitialMessageConsumer()
function checkInitialMessage() {
  // The route's first message belongs to the route's chat, not a docked one.
  if (props.docked || props.chatId != null) return
  const initial = consumeInitialMessage(chatId.value, route.query)
  if (!initial) return
  router.replace({ query: {} })
  messageInput.value = initial.text
  for (const id of initial.attachmentIds) {
    addAttachmentFromMediaId(id)
  }
  nextTick(() => sendMessage())
}

// Initialize
// Open external links in system browser instead of the Tauri webview
function handleLinkClick(e) {
  const anchor = e.target.closest('a[href]')
  if (!anchor) return
  const href = anchor.getAttribute('href')
  if (!href || href.startsWith('#') || href.startsWith('/')) return
  e.preventDefault()
  if (isDesktop()) {
    import('../desktop').then(({ desktop }) => desktop.openExternal(href))
  } else {
    window.open(href, '_blank')
  }
}

function resolveChatIdSource(): number | null {
  // Prefer the prop when embedded as a component, otherwise use the route.
  const raw = props.chatId != null ? props.chatId : route.params.id
  if (raw == null || raw === '') return null
  const n = typeof raw === 'number' ? raw : parseInt(String(raw))
  return Number.isFinite(n) ? n : null
}

onMounted(() => {
  chatId.value = resolveChatIdSource()
  if (!props.docked || props.dockWin === 'open') liveState.claim()
  else liveState.stepBack()
  loadChat()
  loadMarkers()
  loadEligibleSkills()
  window.addEventListener('stimpacks-changed', handleSkillsChanged)
  // Set up WebSocket subscriptions (shared singleton handles connection)
  setupWebSocketSubscriptions()
  loadItems().then(() => {
    // Sync agent status from backend (recovers from stale state after server restart)
    syncAgentStatus()
    // Check for pending media after initial load
    checkPendingMedia()
    checkInitialMessage()
    checkDockInitialMessage()
    // Only now: loading the transcript opens its newest artifact, which must not win over the one asked for.
    transcriptLoaded = true
    applyStageIntent()
  })
  // Intercept link clicks in chat messages to open in system browser
  if (messagesContainer.value) {
    messagesContainer.value.addEventListener('click', handleLinkClick)
  }
})

// Handle KeepAlive re-activation (component waking up from cache)
onActivated(async () => {
  liveState.claim()
  // Re-subscribe to WebSocket events when component becomes active again
  setupWebSocketSubscriptions()
  // Events broadcast while this view was cached were never received —
  // reconcile the transcript and agent state with the backend.
  resyncItems()
  syncAgentStatus()
  loadAgentTimers()
  // Wait for route to be fully updated before checking for pending media
  // onActivated can fire before Vue Router finishes updating the route object
  await nextTick()
  checkPendingMedia()
  checkInitialMessage()
  // The first activation comes with the mount, before there is a transcript.
  if (transcriptLoaded) applyStageIntent()
})

// Handle KeepAlive deactivation (component going into cache)
onDeactivated(() => {
  console.log('[onDeactivated] cleaning up WebSocket subscriptions')
  cleanupWebSocketSubscriptions()
  liveState.stepBack()
})

onUnmounted(() => {
  cleanupWebSocketSubscriptions()
  window.removeEventListener('profile-changed', handleProfileChanged)
  window.removeEventListener('markers-changed', loadMarkers)
  window.removeEventListener('stimpacks-changed', handleSkillsChanged)
  if (messagesContainer.value) {
    messagesContainer.value.removeEventListener('click', handleLinkClick)
  }
  if (loadMoreObserver.value) {
    loadMoreObserver.value.disconnect()
  }
})

// Handle profile changes - redirect to chat list since current chat may not exist in new profile
function handleProfileChanged() {
  // A docked chat just goes: the dock reloads for the new profile.
  if (props.docked) return
  console.log('Profile changed in ChatView, redirecting to chat list')
  router.push('/chats')
}

// Listen for profile changes
window.addEventListener('profile-changed', handleProfileChanged)

// Listen for markers config changes
window.addEventListener('markers-changed', loadMarkers)

// Watch for route changes (only relevant when this view owns the route, not
// when it's embedded as a component driven by the chatId prop)
watch(() => route.params.id, (newId) => {
  if (props.chatId != null) return
  if (newId) {
    const parsed = parseInt(newId)
    // Update chatId - subscriptions and liveState queue follow per-chat automatically
    chatId.value = parsed
    loading.value = true
    transcriptLoaded = false
    items.value = []
    // The composer follows this chat's saved draft; other drafts stay intact.
    // Reset agent state for new chat.
    agentRunning.value = false
    agentPaused.value = false
    agentPlanning.value = false
    runningNodes.value = []
    nodeStates.value = {}
    loadChat()
    loadItems().then(() => {
      // Sync agent status for the new chat
      syncAgentStatus()
      checkPendingMedia()
      transcriptLoaded = true
      applyStageIntent()
    })
  }
})

// React to media handed off for the currently-viewed chat ("Send to Chat" to the
// same chat, where the route doesn't change).
watch(pendingMedia, () => {
  checkPendingMedia()
}, { flush: 'post' })

// When embedded, the chatId comes in via prop instead of the route — react
// to prop changes (e.g. the parent flow resolves its scoped chat lazily).
watch(() => props.chatId, (newId) => {
  if (newId == null) return
  const n = resolveChatIdSource()
  if (n == null || n === chatId.value) return
  chatId.value = n
  loading.value = true
  items.value = []
  agentRunning.value = false
  agentPaused.value = false
  agentPlanning.value = false
  runningNodes.value = []
  nodeStates.value = {}
  loadChat()
  loadItems().then(() => {
    syncAgentStatus()
  })
})

// Sync agent status and persisted queue on WebSocket reconnect
// This recovers from stale state if server restarted during agent execution
watch(wsConnected, (connected, wasConnected) => {
  if (connected && !wasConnected && chatId.value) {
    console.log('[WebSocket] Reconnected, syncing agent status')
    syncAgentStatus()
    void loadQueue(chatId.value)
  }
})

// Compact header title follows the chat name (cleared per route by App.vue).
const renameOpen = ref(false)
watch([() => route.query.rename, () => chat.value?.id], ([flag, id]) => {
  if (narrow.value || flag !== '1' || !id) return
  router.replace({ query: { ...route.query, rename: undefined } })
  if (isCompact.value) renameOpen.value = true
}, { immediate: true })
const moveProjectOpen = ref(false)
const moveEntityToProject = useEntityMove()
async function moveToProject(projectId) {
  const updated = await moveEntityToProject('chat', chatId.value, projectId)
  if (!updated) return
  chat.value = updated
  moveProjectOpen.value = false
}
function updateCompactHeader() {
  if (narrow.value || route.name !== 'chat' || String(route.params.id) !== String(chat.value?.id)) return
  setCompactTitle(chat.value?.name || 'Name this chat…', '', () => { renameOpen.value = true })
  setCompactMenu([
    { label: 'Rename', run: () => { renameOpen.value = true } },
    { label: 'Move to project', run: () => { moveProjectOpen.value = true } },
    ...(agentChatId.value ? [{ label: 'Copy chat reference', run: copyChatReference }] : []),
    { label: 'Fork chat', run: forkChat },
    { label: 'Make a copy', run: cloneChat },
    { label: 'Settings', run: toggleSettingsPanel },
    { label: 'Switch view', run: toggleView },
    { label: 'Copy raw messages', run: copyAllRawMessages },
    { label: 'Clear messages', run: clearChat, destructive: true },
    { label: 'Delete', run: confirmDelete, destructive: true },
  ])
}
watch([() => chat.value?.id, () => chat.value?.name], updateCompactHeader)
onActivated(updateCompactHeader)
</script>

<style scoped>
.chat-split { container: chat-split / inline-size; }
.agent-panel { width: clamp(360px, 42%, 640px); }
@container chat-split (width < 800px) {
  .agent-panel { position: absolute; inset: 0; width: 100%; z-index: 1; }
}
/* Items are flex children of a row; without this a wide code block or long
   token stretches the bubble past the transcript column and clips at its edge. */
.chat-item-wrapper {
  min-width: 0;
  max-width: 100%;
}

/* Artifact stage enter/leave: slides along the right edge. The content area
   is overflow-hidden so the off-screen position is clipped. */
.stage-enter-active,
.stage-leave-active {
  /* Same curve as Tailwind's ease-out on the chat column, so the squeeze and
     the slide track each other exactly. */
  transition: transform 180ms cubic-bezier(0, 0, 0.2, 1);
}
.stage-enter-from,
.stage-leave-to {
  transform: translateX(100%);
}
/* Fade only. A slide offsets the item's box while it runs, and the browser
   replays this whenever an item is rendered again (content-visibility), so a
   reader parked mid-transcript would see the text move by up to 10px. */
.chat-item {
  animation: fadeIn 0.2s ease-in;
}

@keyframes fadeIn {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}

/* JSON syntax highlighting - dark theme */
[data-theme="dark"] .json-highlighted :deep(.json-key) {
  color: #93c5fd; /* blue-300 */
}
[data-theme="dark"] .json-highlighted :deep(.json-string) {
  color: #86efac; /* green-300 */
}
[data-theme="dark"] .json-highlighted :deep(.json-number) {
  color: #fdba74; /* orange-300 */
}
[data-theme="dark"] .json-highlighted :deep(.json-boolean) {
  color: #c4b5fd; /* violet-300 */
}

/* JSON syntax highlighting - light theme */
[data-theme="light"] .json-highlighted :deep(.json-key) {
  color: #2563eb; /* blue-600 */
}
[data-theme="light"] .json-highlighted :deep(.json-string) {
  color: #16a34a; /* green-600 */
}
[data-theme="light"] .json-highlighted :deep(.json-number) {
  color: #ea580c; /* orange-600 */
}
[data-theme="light"] .json-highlighted :deep(.json-boolean) {
  color: #7c3aed; /* violet-600 */
}

/* Debug view action buttons - dark theme */
[data-theme="dark"] .debug-btn-purple { background: rgb(88 28 135 / 0.5); color: #c4b5fd; }
[data-theme="dark"] .debug-btn-purple:hover { background: #7e22ce; color: #fff; }
[data-theme="dark"] .debug-btn-emerald { background: rgb(6 78 59 / 0.5); color: #6ee7b7; }
[data-theme="dark"] .debug-btn-emerald:hover { background: #047857; color: #fff; }
[data-theme="dark"] .debug-btn-amber { background: rgb(120 53 15 / 0.5); color: #fcd34d; }
[data-theme="dark"] .debug-btn-amber:hover { background: #b45309; color: #fff; }
[data-theme="dark"] .debug-btn-red { background: rgb(127 29 29 / 0.5); color: #fca5a5; }
[data-theme="dark"] .debug-btn-red:hover { background: #b91c1c; color: #fff; }

/* Debug view action buttons - light theme */
[data-theme="light"] .debug-btn-purple { background: #ede9fe; color: #6d28d9; }
[data-theme="light"] .debug-btn-purple:hover { background: #ddd6fe; color: #5b21b6; }
[data-theme="light"] .debug-btn-emerald { background: #d1fae5; color: #047857; }
[data-theme="light"] .debug-btn-emerald:hover { background: #a7f3d0; color: #065f46; }
[data-theme="light"] .debug-btn-amber { background: #fef3c7; color: #b45309; }
[data-theme="light"] .debug-btn-amber:hover { background: #fde68a; color: #92400e; }
[data-theme="light"] .debug-btn-red { background: #fee2e2; color: #b91c1c; }
[data-theme="light"] .debug-btn-red:hover { background: #fecaca; color: #991b1b; }

/* Animated thinking dots */
.thinking-dots::after {
  content: '';
  animation: thinkingDots 1.5s infinite;
}

@keyframes thinkingDots {
  0%, 20% { content: '.'; }
  40% { content: '..'; }
  60%, 100% { content: '...'; }
}

/* Typing indicator dots */
.typing-dot {
  width: 8px;
  height: 8px;
  background-color: var(--color-text-muted);
  border-radius: 50%;
  animation: typingBounce 1.4s infinite ease-in-out both;
}

.typing-dot:nth-child(1) {
  animation-delay: 0s;
}

.typing-dot:nth-child(2) {
  animation-delay: 0.16s;
}

.typing-dot:nth-child(3) {
  animation-delay: 0.32s;
}

@keyframes typingBounce {
  0%, 80%, 100% {
    transform: scale(0.6);
    opacity: 0.4;
  }
  40% {
    transform: scale(1);
    opacity: 1;
  }
}

/* Fade transition for drop overlay */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.15s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}

/* ─── Activity Group ─── */
.activity-group {
  max-width: 100%;
  min-width: 0;
}

.activity-summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  /* The chevron's stroke sits on the column's left edge, the same edge the
     bubbles and artwork start on; the hover wash reaches past it. */
  margin-left: -7px;
  padding: 5px 10px 5px 2px;
  border-radius: 6px;
  cursor: pointer;
  user-select: none;
  font-size: 13px;
  line-height: 1.3;
  color: var(--color-text-secondary, #9ca3af);
  background: transparent;
  border: 1px solid transparent;
  transition: background-color 0.15s ease, color 0.15s ease;
}
.activity-summary:hover {
  background: var(--color-overlay-faint, rgba(255,255,255,0.04));
  color: var(--color-text-primary, #e5e7eb);
}

.activity-chevron {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
  transition: transform 0.2s ease;
  opacity: 0.5;
}

.activity-pulse {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #3b82f6; /* blue-500 — running bucket, statusColors.ts */
  flex-shrink: 0;
  animation: pulse-soft 1.8s cubic-bezier(0.4, 0, 0.6, 1) infinite;
}

.activity-tool-list {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  flex-wrap: wrap;
}

.activity-tool-name {
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
}

.activity-thinking {
  opacity: 0.5;
  font-size: 12px;
  white-space: nowrap;
}
.activity-thinking::before {
  content: '·';
  margin-right: 6px;
  opacity: 0.5;
}
.activity-thinking--solo::before {
  display: none;
}

/* Timeline — tree-line connector style */
.activity-timeline {
  margin-top: 4px;
  margin-left: 18px;
}

.activity-step {
  position: relative;
  display: flex;
  align-items: flex-start;
  min-height: 28px;
}

/* Connector: vertical line + horizontal branch */
.activity-step-connector {
  position: relative;
  width: 16px;
  flex-shrink: 0;
  align-self: stretch;
}

/* Vertical line running down from previous step */
.activity-step-connector::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 1px;
  background: var(--color-edge-subtle, rgba(255,255,255,0.1));
}

/* Last step: vertical line only goes to the branch, not past it */
.activity-step--last .activity-step-connector::before {
  bottom: auto;
  height: 14px;
}

/* Horizontal branch arm */
.activity-step-branch {
  position: absolute;
  left: 0;
  top: 13px;
  width: 12px;
  height: 1px;
  background: var(--color-edge-subtle, rgba(255,255,255,0.1));
}

.activity-details {
  cursor: default;
}

/* Nested delegate timeline — connector lines.
   Per-step ::before vertical lines can gap inside <details>.
   Fix: continuous border-left on the timeline, suppress per-step verticals. */
.activity-details > .activity-timeline {
  border-left: 1px solid var(--color-edge-subtle, rgba(255,255,255,0.1));
  margin-left: 0;
  margin-top: 2px;
}
.activity-details > .activity-timeline .activity-step-connector::before {
  display: none;
}
.activity-details > .activity-timeline .activity-step-connector {
  width: 12px;
}
.activity-details > .activity-timeline .activity-step-branch {
  left: 0;
  width: 10px;
}

.activity-details summary {
  cursor: pointer;
  list-style: none;
}
.activity-details summary::-webkit-details-marker {
  display: none;
}
.activity-details[open] > summary .activity-chevron {
  transform: rotate(90deg);
}

.activity-step-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  padding: 3px 8px;
  border-radius: 6px;
  transition: background 0.1s ease;
}
.activity-step-summary:hover {
  background: var(--color-surface, rgba(255,255,255,0.04));
}

.activity-step-name {
  font-size: 12px;
  font-weight: 500;
  color: var(--color-text-primary, #e5e7eb);
}

.activity-step-preview {
  font-family: var(--font-mono, ui-monospace, monospace);
  color: var(--color-text-tertiary, #6b7280);
  font-size: 11px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 350px;
}

/* Expanded detail: hairline row, not a nested fill box (DESIGN.md §1.4
   depth budget — the code block below is the one fill in this stack). */
.activity-step-content {
  margin: 2px 0 6px 4px;
  padding: 8px 4px 4px;
  border-top: 1px solid var(--color-edge-subtle, rgba(255,255,255,0.06));
  max-height: 300px;
  overflow-y: auto;
}

.activity-code-block {
  border-radius: 6px;
  background: rgba(0,0,0,0.2);
  padding: 10px 12px;
  overflow-x: auto;
}

/* Light theme overrides */
[data-theme="light"] .activity-summary {
  color: #6b7280;
}
[data-theme="light"] .activity-summary:hover {
  background: #f3f4f6;
  color: #374151;
}
[data-theme="light"] .activity-step-connector::before,
[data-theme="light"] .activity-step-branch {
  background: #d1d5db;
}
[data-theme="light"] .activity-details > .activity-timeline {
  border-left-color: #d1d5db;
}
[data-theme="light"] .activity-step-name {
  color: #374151;
}
[data-theme="light"] .activity-step-preview {
  color: #9ca3af;
}
[data-theme="light"] .activity-step-summary:hover {
  background: #f3f4f6;
}
[data-theme="light"] .activity-step-content {
  border-color: #e5e7eb;
}
[data-theme="light"] .activity-code-block {
  background: #f3f4f6;
}
</style>
