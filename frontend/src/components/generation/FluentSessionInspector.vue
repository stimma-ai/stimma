<template>
  <!-- Dev: inspect the tab's Fluent scoped chat sessions, sequential parent turns,
       and ephemeral forks branching off the conversation spine. -->
  <Modal :show="show" size="custom" custom-class="w-[1160px] max-w-[calc(100vw-2rem)]" @close="emit('close')">
    <div class="flex flex-col h-[min(88dvh,840px)]" data-fluent-session-inspector>
      <!-- Header -->
      <div class="flex items-center gap-2 px-4 pt-3 pb-2.5">
        <button
          v-if="isCompact && paneDetail"
          type="button"
          class="-ml-1.5 p-1 rounded-md text-content-tertiary hover:text-content hover:bg-overlay-subtle coarse:min-h-11 coarse:min-w-11 flex items-center justify-center"
          aria-label="Back to sessions"
          @click="paneDetail = false"
        >
          <ChevronLeftIcon class="w-icon-nav h-icon-nav" />
        </button>
        <span class="text-[14px] font-semibold text-content">Fluent Sessions</span>
        <span class="text-[10px] font-medium text-amber-600 dark:text-amber-400 bg-amber-500/15 px-1.5 py-0.5 rounded-md">Dev</span>
        <span
          v-if="activeScopeKey"
          class="min-w-0 truncate text-[11px] text-content-muted font-mono tabular-nums"
          :title="activeScopeKey"
        >
          {{ activeScopeKey }}
          <template v-if="trace">
            · {{ trace.sessions.length }} {{ trace.sessions.length === 1 ? 'session' : 'sessions' }}
            · {{ totalParentCalls }} parent · {{ totalForkCalls }} {{ totalForkCalls === 1 ? 'fork' : 'forks' }}
          </template>
        </span>
        <span class="flex-1" />
        <button
          type="button"
          class="flex items-center gap-1 text-[12px] text-content-tertiary hover:text-content px-2 py-1 rounded-md hover:bg-overlay-subtle disabled:opacity-50"
          :disabled="loading"
          title="Refresh session history"
          @click="load()"
        >
          <ArrowPathIcon :class="['w-3.5 h-3.5', loading ? 'animate-spin' : '']" />
          <span>Refresh</span>
        </button>
        <button
          v-if="trace"
          type="button"
          class="flex items-center gap-1 text-[12px] text-content-tertiary hover:text-content px-2 py-1 rounded-md hover:bg-overlay-subtle"
          title="Copy full session trace JSON"
          @click="copyJson"
        >
          <ClipboardIcon class="w-3.5 h-3.5" />
          <span>{{ copiedJson ? 'Copied' : 'Copy JSON' }}</span>
        </button>
        <button
          type="button"
          class="text-content-tertiary hover:text-content p-1 rounded-md hover:bg-overlay-subtle"
          aria-label="Close"
          @click="emit('close')"
        >✕</button>
      </div>

      <div v-if="error" class="mx-4 mb-3 rounded-md bg-red-500/10 px-3 py-2 text-[12px] text-red-400">
        {{ error }}
      </div>
      <div
        v-else-if="loading && !trace"
        class="flex-1 flex items-center justify-center gap-2 text-[12px] text-content-secondary border-t border-edge-subtle"
      >
        <Spinner size="sm" /> Loading session history…
      </div>
      <div
        v-else-if="!activeScopeKey"
        class="flex-1 flex flex-col items-center justify-center gap-1.5 px-6 text-center border-t border-edge-subtle"
      >
        <div class="text-[13px] font-medium text-content-secondary">No Fluent scope bound to this tab</div>
        <div class="text-[12px] text-content-muted max-w-md">
          This tool view doesn’t have a Fluent session scope key yet.
        </div>
      </div>
      <div
        v-else-if="trace && trace.sessions.length === 0"
        class="flex-1 flex flex-col items-center justify-center gap-2 px-6 text-center border-t border-edge-subtle"
        data-session-empty
      >
        <div class="text-[13px] font-medium text-content-secondary">No Fluent calls recorded for this tab yet</div>
        <div class="text-[12px] text-content-muted max-w-md">
          Parent session turns (age checks, input roles, element resolution) and parallel forks
          (slot reads, edit checks, suggestions, streaming variants, Improve, Translate, Ideogram JSON)
          will appear here as you work.
        </div>
        <div class="mt-1 font-mono text-[11px] text-content-muted">scope: {{ trace.scope_key }}</div>
      </div>

      <div v-else-if="trace" class="flex-1 min-h-0 flex border-t border-edge-subtle">
        <!-- Left sidebar: sessions breakdown -->
        <nav
          v-show="!isCompact || !paneDetail"
          class="w-72 compact:w-full shrink-0 overflow-y-auto overscroll-contain border-r border-edge-subtle compact:border-r-0 py-2"
          aria-label="Fluent sessions"
        >
          <div class="px-3 pb-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-content-muted">
            Sessions ({{ trace.sessions.length }})
          </div>
          <button
            v-for="s in trace.sessions"
            :key="s.session_id"
            type="button"
            data-session-row
            :data-session-id="s.session_id"
            :data-session-status="s.status"
            :class="[
              'w-full text-left px-3 py-2 coarse:py-3 border-l-2 transition-colors',
              selectedSessionId === s.session_id
                ? 'bg-selection/15 border-accent text-content'
                : 'border-transparent text-content-secondary hover:bg-overlay-subtle hover:text-content',
            ]"
            @click="selectSession(s.session_id)"
          >
            <div class="flex items-center gap-1.5">
              <span
                :class="[
                  'inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0',
                  s.status === 'live'
                    ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                    : s.status === 'ended'
                      ? 'bg-overlay-subtle text-content-tertiary'
                      : 'bg-amber-500/15 text-amber-600 dark:text-amber-400',
                ]"
              >
                <span v-if="s.status === 'live'" class="w-1.5 h-1.5 rounded-full bg-emerald-500" />
                {{ s.status === 'live' ? 'Live' : s.status === 'ended' ? 'Ended' : 'Pre-session' }}
              </span>
              <span class="font-mono text-[12px] font-medium truncate">
                {{ s.chat_id !== null ? `Chat #${s.chat_id}` : 'Unassigned' }}
              </span>
              <span class="flex-1" />
              <Spinner v-if="s.running_count > 0" size="sm" />
            </div>
            <div class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] font-mono tabular-nums text-content-muted">
              <span>{{ s.parent_count }} parent</span>
              <span>·</span>
              <span>{{ s.fork_count }} {{ s.fork_count === 1 ? 'fork' : 'forks' }}</span>
              <span v-if="s.error_count > 0" class="text-red-400">· {{ s.error_count }} err</span>
            </div>
            <div v-if="s.driver || s.model" class="mt-0.5 text-[10.5px] font-mono text-content-tertiary truncate">
              {{ [s.driver, s.model].filter(Boolean).join(' · ') }}
            </div>
            <div v-if="s.created_at" class="mt-0.5 text-[10px] text-content-muted tabular-nums">
              {{ formatTraceTimestamp(s.created_at) }}
              <template v-if="s.ended_at"> → {{ formatTraceTime(s.ended_at) }}</template>
            </div>
          </button>
        </nav>

        <!-- Right pane: selected session details & conversation timeline with forks -->
        <section
          v-show="!isCompact || paneDetail"
          class="flex-1 min-w-0 flex flex-col overflow-hidden"
        >
          <template v-if="selectedSession">
            <!-- Session summary bar -->
            <div class="shrink-0 px-4 py-2.5 border-b border-edge-subtle bg-surface-overlay/40 space-y-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-mono text-[13px] font-semibold text-content">
                  {{ selectedSession.chat_id !== null ? `Chat #${selectedSession.chat_id}` : 'Unassigned calls' }}
                </span>
                <span
                  :class="[
                    'px-1.5 py-0.5 rounded text-[10.5px] font-medium',
                    selectedSession.status === 'live'
                      ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                      : selectedSession.status === 'ended'
                        ? 'bg-overlay-subtle text-content-tertiary'
                        : 'bg-amber-500/15 text-amber-600 dark:text-amber-400',
                  ]"
                >
                  {{ selectedSession.status === 'live' ? 'Live session' : selectedSession.status === 'ended' ? 'Ended' : 'Pre-session' }}
                </span>
                <span v-if="selectedSession.driver || selectedSession.model" class="font-mono text-[11px] text-content-secondary">
                  {{ [selectedSession.driver, selectedSession.model].filter(Boolean).join(' · ') }}
                </span>
                <span class="flex-1" />
                <button
                  type="button"
                  class="text-[11px] text-content-tertiary hover:text-content px-2 py-0.5 rounded hover:bg-overlay-subtle"
                  @click="showSystemPrompt = !showSystemPrompt"
                >
                  {{ showSystemPrompt ? 'Hide system prompt' : 'System prompt' }}
                </button>
                <button
                  v-if="selectedSession.runtime_sessions.length > 0"
                  type="button"
                  class="text-[11px] text-content-tertiary hover:text-content px-2 py-0.5 rounded hover:bg-overlay-subtle"
                  @click="showVendorSessions = !showVendorSessions"
                >
                  Vendor sessions ({{ selectedSession.runtime_sessions.length }})
                </button>
              </div>

              <!-- Collapsible system prompt -->
              <div
                v-if="showSystemPrompt"
                class="rounded-md border border-edge-subtle bg-surface px-3 py-2 text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap select-text max-h-40 overflow-y-auto"
                data-system-prompt
              >
                {{ trace.system_prompt }}
              </div>

              <!-- Collapsible vendor RuntimeSession rows -->
              <div
                v-if="showVendorSessions && selectedSession.runtime_sessions.length > 0"
                class="rounded-md border border-edge-subtle bg-surface px-3 py-2 space-y-1 text-[11px] font-mono"
                data-vendor-sessions
              >
                <div
                  v-for="rs in selectedSession.runtime_sessions"
                  :key="rs.id"
                  class="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-content-secondary"
                >
                  <span class="text-content-muted">#{{ rs.id }}</span>
                  <span
                    :class="[
                      'px-1 py-px rounded text-[10px]',
                      rs.state === 'active'
                        ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                        : 'bg-overlay-subtle text-content-tertiary',
                    ]"
                  >{{ rs.state }}</span>
                  <span>{{ rs.driver }}</span>
                  <span v-if="rs.model" class="text-content-tertiary">{{ rs.model }}</span>
                  <span v-if="rs.vendor_session_id" class="text-content-muted truncate max-w-[260px]" :title="rs.vendor_session_id">
                    vendor: {{ rs.vendor_session_id }}
                  </span>
                  <span v-if="rs.created_at" class="text-content-muted ml-auto tabular-nums">{{ formatTraceTime(rs.created_at) }}</span>
                </div>
              </div>

              <!-- Filters & expand toggle -->
              <div class="flex flex-wrap items-center gap-1.5">
                <button
                  v-for="opt in filterOptions"
                  :key="opt.value"
                  type="button"
                  :data-trace-filter="opt.value"
                  :class="[
                    'px-2 py-0.5 rounded-md text-[11px] font-medium transition-colors',
                    filter === opt.value
                      ? 'bg-selection/20 text-content'
                      : 'text-content-tertiary hover:text-content hover:bg-overlay-subtle',
                  ]"
                  @click="filter = opt.value"
                >
                  {{ opt.label }} <span class="font-mono tabular-nums opacity-75">({{ opt.count }})</span>
                </button>
                <span class="flex-1" />
                <button
                  type="button"
                  class="text-[11px] text-content-tertiary hover:text-content px-2 py-0.5 rounded hover:bg-overlay-subtle"
                  @click="toggleExpandAll"
                >
                  {{ allExpanded ? 'Collapse all' : 'Expand all' }}
                </button>
              </div>

              <div
                v-if="selectedSession.has_reconstructed_turns"
                class="rounded-md bg-amber-500/10 border border-amber-500/20 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
              >
                Some parent turns were reconstructed from saved DB history. Ephemeral forks from before the last backend restart are not persisted.
              </div>
            </div>

            <!-- Conversation spine + branching forks -->
            <div class="flex-1 min-h-0 overflow-y-auto overscroll-contain px-4 py-3" data-session-timeline>
              <div v-if="timeline.length === 0" class="py-10 text-center text-[12px] text-content-muted">
                No calls match the current filter.
              </div>

              <div v-else class="relative pl-5 space-y-4">
                <!-- Vertical parent conversation spine -->
                <div class="absolute left-[7px] top-2 bottom-2 w-[2px] bg-edge-subtle rounded-full" aria-hidden="true" />

                <div v-for="node in timeline" :key="node.key" class="relative space-y-2" data-timeline-node>
                  <!-- Spine node marker -->
                  <span
                    :class="[
                      'absolute -left-5 top-2.5 w-3.5 h-3.5 rounded-full border-2 bg-surface flex items-center justify-center',
                      node.parent
                        ? isErrorStatus(node.parent.status)
                          ? 'border-red-500'
                          : node.parent.status === 'running'
                            ? 'border-amber-500'
                            : 'border-accent'
                        : 'border-edge border-dashed',
                    ]"
                    aria-hidden="true"
                  >
                    <span
                      v-if="node.parent"
                      :class="[
                        'w-1.5 h-1.5 rounded-full',
                        isErrorStatus(node.parent.status)
                          ? 'bg-red-500'
                          : node.parent.status === 'running'
                            ? 'bg-amber-500 animate-pulse'
                            : 'bg-accent',
                      ]"
                    />
                  </span>

                  <!-- Parent turn card (full or compact context anchor when filtered) -->
                  <template v-if="node.parent">
                    <div
                      v-if="node.parentMatchesFilter"
                      class="rounded-lg border border-edge-subtle bg-surface overflow-hidden"
                      data-trace-call
                      data-call-kind="parent"
                      :data-call-id="node.parent.call_id"
                    >
                      <button
                        type="button"
                        class="w-full text-left px-3 py-2 flex flex-wrap items-center gap-1.5 hover:bg-overlay-subtle/60 transition-colors"
                        :aria-expanded="isExpanded(node.parent.call_id)"
                        @click="toggleExpanded(node.parent.call_id)"
                      >
                        <Caret :open="isExpanded(node.parent.call_id)" class="opacity-70 shrink-0" />
                        <span class="px-1.5 py-0.5 rounded bg-accent/15 text-accent font-mono text-[10.5px] font-semibold shrink-0">
                          {{ node.parent.turn_index !== null ? `T${node.parent.turn_index}` : 'Parent' }}
                        </span>
                        <span class="text-[12.5px] font-medium text-content truncate max-w-[360px]">
                          {{ node.parent.label }}
                        </span>
                        <span class="font-mono text-[10px] px-1.5 py-px rounded bg-overlay-subtle text-content-tertiary">
                          {{ node.parent.op }}
                        </span>
                        <span :class="statusBadgeClass(node.parent.status)">
                          {{ node.parent.status }}
                        </span>
                        <span
                          v-if="node.parent.source === 'db'"
                          class="font-mono text-[10px] px-1 py-px rounded bg-overlay-subtle text-content-muted"
                          title="Reconstructed from persisted chat history"
                        >DB</span>
                        <span
                          v-if="node.parent.image_count > 0"
                          class="font-mono text-[10px] px-1 py-px rounded bg-overlay-subtle text-content-tertiary"
                        >{{ node.parent.image_count }} img</span>
                        <span class="flex-1" />
                        <span class="font-mono text-[10.5px] tabular-nums text-content-muted">
                          {{ formatDuration(node.parent.duration_ms) }}
                        </span>
                        <span class="font-mono text-[10.5px] tabular-nums text-content-muted">
                          {{ formatTraceTime(node.parent.started_at) }}
                        </span>
                      </button>

                      <!-- Collapsed preview -->
                      <div
                        v-if="!isExpanded(node.parent.call_id)"
                        class="px-3 pb-2 -mt-0.5 text-[11.5px] font-mono truncate"
                        :class="node.parent.error ? 'text-red-400' : 'text-content-muted'"
                      >
                        {{ node.parent.error || previewText(node.parent.response_text || node.parent.request_text) || '—' }}
                      </div>

                      <!-- Expanded details -->
                      <div
                        v-else
                        class="border-t border-edge-subtle px-3 py-2.5 space-y-2.5 bg-surface-overlay/30"
                        data-call-details
                      >
                        <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] font-mono text-content-muted">
                          <span>id: {{ node.parent.call_id }}</span>
                          <span v-if="node.parent.driver">driver: {{ node.parent.driver }}</span>
                          <span v-if="node.parent.model">model: {{ node.parent.model }}</span>
                          <span>source: {{ node.parent.source }}</span>
                          <span v-if="node.parent.duration_ms !== null">duration: {{ formatDuration(node.parent.duration_ms) }}</span>
                        </div>

                        <div
                          v-if="node.parent.error"
                          class="rounded-md bg-red-500/10 border border-red-500/20 px-2.5 py-1.5 text-[11.5px] text-red-400 font-mono whitespace-pre-wrap"
                        >
                          <strong v-if="node.parent.error_code">[{{ node.parent.error_code }}] </strong>{{ node.parent.error }}
                        </div>

                        <div v-if="node.parent.request_system" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">Task instructions</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(node.parent.request_system)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap break-words max-h-48 overflow-y-auto select-text">{{ node.parent.request_system }}</pre>
                        </div>

                        <div v-if="node.parent.request_text" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">Request</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(node.parent.request_text)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap break-words max-h-56 overflow-y-auto select-text">{{ node.parent.request_text }}</pre>
                        </div>

                        <div v-if="node.parent.response_text !== null" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">Response</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(node.parent.response_text)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content whitespace-pre-wrap break-words max-h-64 overflow-y-auto select-text">{{ node.parent.response_text }}</pre>
                        </div>
                      </div>
                    </div>

                    <!-- Compact context anchor when parent is filtered out but its forks match -->
                    <div
                      v-else
                      class="inline-flex items-center gap-1.5 px-2 py-1 rounded-md bg-overlay-subtle/70 text-[11px] text-content-muted"
                    >
                      <span class="font-mono font-semibold text-content-tertiary">T{{ node.parent.turn_index }}</span>
                      <span>{{ node.parent.label }}</span>
                    </div>
                  </template>

                  <!-- Non-parent anchor label (e.g. turn-0 forks before any parent turn) -->
                  <div v-else class="text-[11px] font-medium text-content-tertiary pt-1">
                    <template v-if="node.anchorTurn === 0">Before first parent turn (Turn 0)</template>
                    <template v-else-if="node.anchorTurn !== null">After parent turn T{{ node.anchorTurn }}</template>
                    <template v-else>Unattached forks</template>
                  </div>

                  <!-- Ephemeral forks branching off this point in the conversation -->
                  <div
                    v-if="node.forks.length > 0"
                    class="ml-3 pl-4 border-l-2 border-dashed border-sky-500/45 space-y-2"
                    data-fork-branch
                    :data-anchor-turn="node.anchorTurn ?? ''"
                  >
                    <div class="flex items-center gap-1.5 text-[11px] text-sky-600 dark:text-sky-400 font-medium">
                      <span class="font-mono">↳</span>
                      <span>
                        {{ node.forks.length }} ephemeral {{ node.forks.length === 1 ? 'fork' : 'forks' }}
                        <template v-if="node.anchorTurn === 0">with empty parent prefix</template>
                        <template v-else-if="node.anchorTurn !== null">off T{{ node.anchorTurn }} (discarded after reply)</template>
                      </span>
                    </div>

                    <div
                      v-for="fork in node.forks"
                      :key="fork.call_id"
                      class="rounded-lg border border-sky-500/25 bg-sky-500/[0.04] overflow-hidden"
                      data-trace-call
                      data-call-kind="fork"
                      :data-call-id="fork.call_id"
                    >
                      <button
                        type="button"
                        class="w-full text-left px-3 py-2 flex flex-wrap items-center gap-1.5 hover:bg-sky-500/[0.08] transition-colors"
                        :aria-expanded="isExpanded(fork.call_id)"
                        @click="toggleExpanded(fork.call_id)"
                      >
                        <Caret :open="isExpanded(fork.call_id)" class="opacity-70 shrink-0" />
                        <span class="px-1.5 py-0.5 rounded bg-sky-500/15 text-sky-600 dark:text-sky-400 font-mono text-[10px] font-semibold shrink-0">
                          Fork
                        </span>
                        <span class="text-[12px] font-medium text-content truncate max-w-[320px]">
                          {{ fork.label }}
                        </span>
                        <span class="font-mono text-[10px] px-1.5 py-px rounded bg-overlay-subtle text-content-tertiary">
                          {{ fork.op }}
                        </span>
                        <span
                          :class="forkBadgeClass(forkModeBadge(fork).tone)"
                          :title="forkModeBadge(fork).detail ?? undefined"
                          data-fork-mode-badge
                        >
                          {{ forkModeBadge(fork).label }}
                        </span>
                        <span :class="statusBadgeClass(fork.status)">
                          {{ fork.status }}
                        </span>
                        <span
                          v-if="fork.image_count > 0"
                          class="font-mono text-[10px] px-1 py-px rounded bg-overlay-subtle text-content-tertiary"
                        >{{ fork.image_count }} img</span>
                        <span class="flex-1" />
                        <span class="font-mono text-[10.5px] tabular-nums text-content-muted">
                          {{ formatDuration(fork.duration_ms) }}
                        </span>
                        <span class="font-mono text-[10.5px] tabular-nums text-content-muted">
                          {{ formatTraceTime(fork.started_at) }}
                        </span>
                      </button>

                      <!-- Collapsed preview -->
                      <div
                        v-if="!isExpanded(fork.call_id)"
                        class="px-3 pb-2 -mt-0.5 text-[11.5px] font-mono truncate"
                        :class="fork.error ? 'text-red-400' : 'text-content-muted'"
                      >
                        {{ fork.error || previewText(fork.response_text || fork.request_text) || '—' }}
                      </div>

                      <!-- Expanded details -->
                      <div
                        v-else
                        class="border-t border-sky-500/20 px-3 py-2.5 space-y-2.5 bg-surface/75"
                        data-call-details
                      >
                        <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] font-mono text-content-muted">
                          <span>id: {{ fork.call_id }}</span>
                          <span>forked off: {{ fork.parent_turn_index !== null ? `T${fork.parent_turn_index}` : '—' }}</span>
                          <span v-if="fork.driver">driver: {{ fork.driver }}</span>
                          <span v-if="fork.model">model: {{ fork.model }}</span>
                          <span v-if="fork.fork_mode">mode: {{ fork.fork_mode }}</span>
                          <span
                            v-if="fork.vendor_session_id"
                            class="truncate max-w-[240px]"
                            :title="fork.vendor_session_id"
                            data-fork-vendor-session
                          >vendor: {{ fork.vendor_session_id }}</span>
                          <span v-if="fork.duration_ms !== null">duration: {{ formatDuration(fork.duration_ms) }}</span>
                        </div>

                        <div
                          v-if="forkModeBadge(fork).detail"
                          class="text-[11px] text-content-tertiary"
                        >
                          {{ forkModeBadge(fork).detail }}
                        </div>

                        <div
                          v-if="fork.error"
                          class="rounded-md bg-red-500/10 border border-red-500/20 px-2.5 py-1.5 text-[11.5px] text-red-400 font-mono whitespace-pre-wrap"
                        >
                          <strong v-if="fork.error_code">[{{ fork.error_code }}] </strong>{{ fork.error }}
                        </div>

                        <div v-if="fork.system_prompt_override" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">System prompt override</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(fork.system_prompt_override)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap break-words max-h-40 overflow-y-auto select-text">{{ fork.system_prompt_override }}</pre>
                        </div>

                        <div v-if="fork.request_system" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">Task instructions</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(fork.request_system)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap break-words max-h-48 overflow-y-auto select-text">{{ fork.request_system }}</pre>
                        </div>

                        <div v-if="fork.request_text" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">Request</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(fork.request_text)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap break-words max-h-56 overflow-y-auto select-text">{{ fork.request_text }}</pre>
                        </div>

                        <div v-if="fork.response_text !== null" class="space-y-1">
                          <div class="flex items-center justify-between">
                            <span class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">Response</span>
                            <button type="button" class="text-[10.5px] text-content-muted hover:text-content" @click="copyText(fork.response_text)">Copy</button>
                          </div>
                          <pre class="rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono text-content whitespace-pre-wrap break-words max-h-64 overflow-y-auto select-text">{{ fork.response_text }}</pre>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </template>
          <div v-else class="flex-1 flex items-center justify-center text-[12px] text-content-muted">
            Select a session
          </div>
        </section>
      </div>
    </div>
  </Modal>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { ArrowPathIcon, ChevronLeftIcon, ClipboardIcon } from '@heroicons/vue/24/outline'
import Modal from '../ui/Modal.vue'
import Caret from '../ui/Caret.vue'
import Spinner from '../ui/Spinner.vue'
import { useViewport } from '../../composables/useViewport'
import type { PromptProgram } from '../../composables/usePromptProgram'
import {
  buildSessionTimeline,
  forkModeBadge,
  formatDuration,
  formatTraceTime,
  formatTraceTimestamp,
  isErrorStatus,
  previewText,
  type FluentSessionTraceResponse,
  type FluentTraceSession,
  type ForkModeBadge,
  type TraceCallStatus,
  type TraceFilter,
} from '../../utils/fluentSessionTrace'

const props = defineProps<{
  show: boolean
  program: PromptProgram
}>()
const emit = defineEmits<{ (e: 'close'): void }>()

const { isCompact } = useViewport()

const trace = ref<FluentSessionTraceResponse | null>(null)
const loading = ref(false)
const error = ref('')
const selectedSessionId = ref<string | null>(null)
const filter = ref<TraceFilter>('all')
const expanded = ref<Record<string, boolean>>({})
const showSystemPrompt = ref(false)
const showVendorSessions = ref(false)
const paneDetail = ref(false)
const copiedJson = ref(false)

let abortController: AbortController | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null
let copiedTimer: ReturnType<typeof setTimeout> | null = null

const activeScopeKey = computed(() => props.program?.scopeKey?.value ?? null)

const selectedSession = computed<FluentTraceSession | null>(() => {
  if (!trace.value) return null
  if (selectedSessionId.value) {
    const found = trace.value.sessions.find((s) => s.session_id === selectedSessionId.value)
    if (found) return found
  }
  return trace.value.sessions[0] ?? null
})

const timeline = computed(() =>
  selectedSession.value ? buildSessionTimeline(selectedSession.value.calls, filter.value) : [],
)

const totalParentCalls = computed(() =>
  (trace.value?.sessions || []).reduce((acc, s) => acc + s.parent_count, 0),
)
const totalForkCalls = computed(() =>
  (trace.value?.sessions || []).reduce((acc, s) => acc + s.fork_count, 0),
)

const filterOptions = computed(() => {
  const s = selectedSession.value
  const total = s ? s.calls.length : 0
  return [
    { value: 'all' as TraceFilter, label: 'All', count: total },
    { value: 'parent' as TraceFilter, label: 'Parent', count: s?.parent_count ?? 0 },
    { value: 'fork' as TraceFilter, label: 'Forks', count: s?.fork_count ?? 0 },
    { value: 'error' as TraceFilter, label: 'Errors', count: s?.error_count ?? 0 },
  ]
})

const visibleCallIds = computed<string[]>(() => {
  const ids: string[] = []
  for (const node of timeline.value) {
    if (node.parent && node.parentMatchesFilter) ids.push(node.parent.call_id)
    for (const f of node.forks) ids.push(f.call_id)
  }
  return ids
})

const allExpanded = computed(() =>
  visibleCallIds.value.length > 0 && visibleCallIds.value.every((id) => !!expanded.value[id]),
)

function isExpanded(callId: string): boolean {
  return !!expanded.value[callId]
}

function toggleExpanded(callId: string) {
  expanded.value = { ...expanded.value, [callId]: !expanded.value[callId] }
}

function toggleExpandAll() {
  const nextVal = !allExpanded.value
  const next = { ...expanded.value }
  for (const id of visibleCallIds.value) next[id] = nextVal
  expanded.value = next
}

function selectSession(sessionId: string) {
  selectedSessionId.value = sessionId
  paneDetail.value = true
}

function clearPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function cancelInFlight() {
  if (abortController) {
    abortController.abort()
    abortController = null
  }
}

async function load(silent = false) {
  clearPoll()
  cancelInFlight()
  if (!props.show) return
  if (typeof props.program?.fetchSessionTrace !== 'function' || !activeScopeKey.value) {
    trace.value = null
    error.value = ''
    return
  }

  const controller = new AbortController()
  abortController = controller
  if (!silent) loading.value = true
  error.value = ''
  try {
    const got = await props.program.fetchSessionTrace(controller.signal)
    if (abortController !== controller) return
    trace.value = got
    if (got && got.sessions.length > 0) {
      const stillPresent = selectedSessionId.value
        && got.sessions.some((s) => s.session_id === selectedSessionId.value)
      if (!stillPresent) {
        selectedSessionId.value = got.sessions[0].session_id
      }
      const anyRunning = got.sessions.some((s) => s.running_count > 0)
      if (anyRunning && props.show) {
        pollTimer = setTimeout(() => { void load(true) }, 2000)
      }
    }
  } catch (e: any) {
    if (e?.name === 'AbortError' || e?.name === 'CanceledError' || e?.code === 'ERR_CANCELED') {
      return
    }
    if (abortController !== controller) return
    error.value = e?.response?.data?.detail?.message
      || e?.response?.data?.detail
      || e?.message
      || 'Couldn’t load Fluent session history.'
  } finally {
    if (abortController === controller) {
      abortController = null
      loading.value = false
    }
  }
}

watch(() => props.show, (open) => {
  if (open) {
    paneDetail.value = false
    void load()
  } else {
    clearPoll()
    cancelInFlight()
  }
}, { immediate: true })

watch([activeScopeKey, () => props.program?.sessionGeneration?.value], () => {
  if (props.show) void load()
})

onUnmounted(() => {
  clearPoll()
  cancelInFlight()
  if (copiedTimer) clearTimeout(copiedTimer)
})

function statusBadgeClass(status: TraceCallStatus): string {
  const base = 'font-mono text-[10px] px-1.5 py-px rounded shrink-0'
  switch (status) {
    case 'completed':
      return `${base} bg-emerald-500/15 text-emerald-600 dark:text-emerald-400`
    case 'running':
      return `${base} bg-amber-500/15 text-amber-600 dark:text-amber-400`
    case 'error':
    case 'timeout':
      return `${base} bg-red-500/15 text-red-500 dark:text-red-400`
    case 'stale':
    case 'canceled':
      return `${base} bg-overlay-subtle text-content-muted`
    default:
      return `${base} bg-overlay-subtle text-content-tertiary`
  }
}

function forkBadgeClass(tone: ForkModeBadge['tone']): string {
  const base = 'font-mono text-[10px] px-1.5 py-px rounded shrink-0'
  switch (tone) {
    case 'good':
      return `${base} bg-emerald-500/15 text-emerald-600 dark:text-emerald-400`
    case 'info':
      return `${base} bg-sky-500/15 text-sky-600 dark:text-sky-400`
    case 'warn':
      return `${base} bg-amber-500/15 text-amber-600 dark:text-amber-400`
    default:
      return `${base} bg-overlay-subtle text-content-tertiary`
  }
}

async function copyText(text: string | null | undefined) {
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // Ignore clipboard errors in non-secure contexts
  }
}

async function copyJson() {
  if (!trace.value) return
  try {
    await navigator.clipboard.writeText(JSON.stringify(trace.value, null, 2))
    copiedJson.value = true
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copiedJson.value = false }, 1500)
  } catch {
    // Ignore clipboard errors
  }
}
</script>
