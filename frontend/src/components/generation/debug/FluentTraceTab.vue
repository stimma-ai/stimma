<template>
  <div class="flex-1 min-h-0 flex flex-col">
    <div v-if="error" class="mx-4 mt-2 mb-3 rounded-md bg-red-500/10 px-3 py-2 text-[12px] text-red-400">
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
      <TraceSessionSidebar
        v-show="!isCompact || !paneDetail"
        :items="sidebarItems"
        :selected-session-id="selectedSession?.session_id ?? null"
        aria-label="Fluent sessions"
        @select="selectSession"
      />

      <section
        v-show="!isCompact || paneDetail"
        class="flex-1 min-w-0 flex flex-col overflow-hidden"
      >
        <template v-if="selectedSession">
          <TraceSessionHeader
            :title="selectedSession.chat_id !== null ? `Chat #${selectedSession.chat_id}` : 'Unassigned calls'"
            :status="selectedSession.status"
            :driver="selectedSession.driver"
            :model="selectedSession.model"
            :system-prompt="trace.system_prompt"
            :runtime-sessions="selectedSession.runtime_sessions"
            :filter="filter"
            :filter-options="filterOptions"
            :all-expanded="allExpanded"
            @update:filter="(v) => { filter = v as TraceFilter }"
            @toggle-expand-all="toggleExpandAll"
          >
            <template #notice>
              <div
                v-if="selectedSession.has_reconstructed_turns"
                class="rounded-md bg-amber-500/10 border border-amber-500/20 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
              >
                Some parent turns were reconstructed from saved DB history. Ephemeral forks from before the last backend restart are not persisted.
              </div>
            </template>
          </TraceSessionHeader>

          <!-- Conversation spine + branching forks -->
          <div class="flex-1 min-h-0 overflow-y-auto overscroll-contain px-4 py-3" data-session-timeline>
            <div v-if="timeline.length === 0" class="py-10 text-center text-[12px] text-content-muted">
              No calls match the current filter.
            </div>

            <div v-else class="relative pl-5 space-y-4">
              <div class="absolute left-[7px] top-2 bottom-2 w-[2px] bg-edge-subtle rounded-full" aria-hidden="true" />

              <div v-for="node in timeline" :key="node.key" class="relative space-y-2" data-timeline-node>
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

                <!-- Parent turn card -->
                <template v-if="node.parent">
                  <TraceCallCard
                    v-if="node.parentMatchesFilter"
                    :call-id="node.parent.call_id"
                    call-kind="parent"
                    :expanded="isExpanded(node.parent.call_id)"
                    :preview="previewText(node.parent.response_text || node.parent.request_text)"
                    :error="node.parent.error"
                    :error-code="node.parent.error_code"
                    :duration-ms="node.parent.duration_ms"
                    :started-at="node.parent.started_at"
                    @toggle="toggleExpanded(node.parent.call_id)"
                  >
                    <template #header-badges>
                      <span class="px-1.5 py-0.5 rounded bg-accent/15 text-accent font-mono text-[10.5px] font-semibold shrink-0">
                        {{ node.parent.turn_index !== null ? `Turn ${node.parent.turn_index}` : 'Parent' }}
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
                    </template>

                    <template #meta>
                      <span>id: {{ node.parent.call_id }}</span>
                      <span v-if="node.parent.driver">driver: {{ node.parent.driver }}</span>
                      <span v-if="node.parent.model">model: {{ node.parent.model }}</span>
                      <span>source: {{ node.parent.source }}</span>
                      <span v-if="node.parent.duration_ms !== null">duration: {{ formatDuration(node.parent.duration_ms) }}</span>
                    </template>

                    <TraceTextSection
                      v-if="node.parent.request_system"
                      label="Task instructions"
                      :text="node.parent.request_system"
                      max-height-class="max-h-48"
                    />
                    <TraceTextSection
                      v-if="node.parent.request_text"
                      label="Request"
                      :text="node.parent.request_text"
                      max-height-class="max-h-56"
                    />
                    <TraceTextSection
                      v-if="node.parent.response_text !== null"
                      label="Response"
                      :text="node.parent.response_text"
                      max-height-class="max-h-64"
                      tone="emphasis"
                    />
                  </TraceCallCard>

                  <!-- Compact context anchor when parent is filtered out but its forks match -->
                  <div
                    v-else
                    class="inline-flex items-center gap-1.5 px-2 py-1 rounded-md bg-overlay-subtle/70 text-[11px] text-content-muted"
                  >
                    <span class="font-mono font-semibold text-content-tertiary">Turn {{ node.parent.turn_index }}</span>
                    <span>{{ node.parent.label }}</span>
                  </div>
                </template>

                <!-- Non-parent anchor label -->
                <div v-else class="text-[11px] font-medium text-content-tertiary pt-1">
                  <template v-if="node.anchorTurn === 0">Before first parent turn (Turn 0)</template>
                  <template v-else-if="node.anchorTurn !== null">After parent Turn {{ node.anchorTurn }}</template>
                  <template v-else>Unattached forks</template>
                </div>

                <!-- Ephemeral forks branching off this point -->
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
                      <template v-else-if="node.anchorTurn !== null">off Turn {{ node.anchorTurn }} (discarded after reply)</template>
                    </span>
                  </div>

                  <TraceCallCard
                    v-for="fork in node.forks"
                    :key="fork.call_id"
                    :call-id="fork.call_id"
                    call-kind="fork"
                    tone="fork"
                    :expanded="isExpanded(fork.call_id)"
                    :preview="previewText(fork.response_text || fork.request_text)"
                    :error="fork.error"
                    :error-code="fork.error_code"
                    :duration-ms="fork.duration_ms"
                    :started-at="fork.started_at"
                    @toggle="toggleExpanded(fork.call_id)"
                  >
                    <template #header-badges>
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
                    </template>

                    <template #meta>
                      <span>id: {{ fork.call_id }}</span>
                      <span>forked off: {{ fork.parent_turn_index !== null ? `Turn ${fork.parent_turn_index}` : '—' }}</span>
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
                    </template>

                    <template #submeta>
                      <div
                        v-if="forkModeBadge(fork).detail"
                        class="text-[11px] text-content-tertiary"
                      >
                        {{ forkModeBadge(fork).detail }}
                      </div>
                    </template>

                    <TraceTextSection
                      v-if="fork.system_prompt_override"
                      label="System prompt override"
                      :text="fork.system_prompt_override"
                      max-height-class="max-h-40"
                    />
                    <TraceTextSection
                      v-if="fork.request_system"
                      label="Task instructions"
                      :text="fork.request_system"
                      max-height-class="max-h-48"
                    />
                    <TraceTextSection
                      v-if="fork.request_text"
                      label="Request"
                      :text="fork.request_text"
                      max-height-class="max-h-56"
                    />
                    <TraceTextSection
                      v-if="fork.response_text !== null"
                      label="Response"
                      :text="fork.response_text"
                      max-height-class="max-h-64"
                      tone="emphasis"
                    />
                  </TraceCallCard>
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
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import Spinner from '../../ui/Spinner.vue'
import TraceCallCard from './TraceCallCard.vue'
import TraceSessionHeader, { type TraceFilterOption } from './TraceSessionHeader.vue'
import TraceSessionSidebar from './TraceSessionSidebar.vue'
import TraceTextSection from './TraceTextSection.vue'
import { useViewport } from '../../../composables/useViewport'
import type { PromptProgram } from '../../../composables/usePromptProgram'
import {
  buildSessionTimeline,
  forkModeBadge,
  type FluentSessionTraceResponse,
  type FluentTraceSession,
  type ForkModeBadge,
  type TraceFilter,
} from '../../../utils/fluentSessionTrace'
import {
  formatDuration,
  isErrorStatus,
  previewText,
  statusBadgeClass,
  type DebugSessionSidebarItem,
} from '../../../utils/llmDebugTrace'

const props = defineProps<{
  active: boolean
  program?: PromptProgram | null
}>()

const { isCompact } = useViewport()

const trace = ref<FluentSessionTraceResponse | null>(null)
const loading = ref(false)
const error = ref('')
const selectedSessionId = ref<string | null>(null)
const filter = ref<TraceFilter>('all')
const expanded = ref<Record<string, boolean>>({})
const paneDetail = ref(false)

let abortController: AbortController | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null

const activeScopeKey = computed(() => props.program?.scopeKey?.value ?? null)

const selectedSession = computed<FluentTraceSession | null>(() => {
  if (!trace.value) return null
  if (selectedSessionId.value) {
    const found = trace.value.sessions.find((s) => s.session_id === selectedSessionId.value)
    if (found) return found
  }
  return trace.value.sessions[0] ?? null
})

const sidebarItems = computed<DebugSessionSidebarItem[]>(() =>
  (trace.value?.sessions ?? []).map((s) => ({
    sessionId: s.session_id,
    chatId: s.chat_id,
    status: s.status,
    runningCount: s.running_count,
    statsParts: [
      `${s.parent_count} parent`,
      `${s.fork_count} ${s.fork_count === 1 ? 'fork' : 'forks'}`,
    ],
    errorCount: s.error_count,
    driver: s.driver,
    model: s.model,
    createdAt: s.created_at,
    endedAt: s.ended_at,
  })),
)

const timeline = computed(() =>
  selectedSession.value ? buildSessionTimeline(selectedSession.value.calls, filter.value) : [],
)

const totalParentCalls = computed(() =>
  (trace.value?.sessions || []).reduce((acc, s) => acc + s.parent_count, 0),
)
const totalForkCalls = computed(() =>
  (trace.value?.sessions || []).reduce((acc, s) => acc + s.fork_count, 0),
)

const summary = computed(() => {
  if (!activeScopeKey.value) return ''
  if (!trace.value) return activeScopeKey.value
  const sc = trace.value.sessions.length
  return `${activeScopeKey.value} · ${sc} ${sc === 1 ? 'session' : 'sessions'} · ${totalParentCalls.value} parent · ${totalForkCalls.value} ${totalForkCalls.value === 1 ? 'fork' : 'forks'}`
})

const hasRunning = computed(() => (trace.value?.sessions ?? []).some((s) => s.running_count > 0))
const hasErrors = computed(() => (trace.value?.sessions ?? []).some((s) => s.error_count > 0))
const canCopy = computed(() => Boolean(trace.value))
const showBackButton = computed(() => isCompact.value && paneDetail.value)

const filterOptions = computed<TraceFilterOption[]>(() => {
  const s = selectedSession.value
  const total = s ? s.calls.length : 0
  return [
    { value: 'all', label: 'All', count: total },
    { value: 'parent', label: 'Parent', count: s?.parent_count ?? 0 },
    { value: 'fork', label: 'Forks', count: s?.fork_count ?? 0 },
    { value: 'error', label: 'Errors', count: s?.error_count ?? 0 },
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

function backToList() {
  paneDetail.value = false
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
  if (!props.active) return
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
        const live = got.sessions.find((s) => s.status === 'live')
        selectedSessionId.value = (live ?? got.sessions[0]).session_id
      }
      const anyRunning = got.sessions.some((s) => s.running_count > 0)
      if (anyRunning && props.active) {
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

function getCopyPayload(): unknown | null {
  if (!trace.value) return null
  return selectedSession.value
    ? { scope_key: trace.value.scope_key, session: selectedSession.value }
    : trace.value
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

watch(() => props.active, (isActive) => {
  if (isActive) {
    selectedSessionId.value = null
    paneDetail.value = false
    void load()
  } else {
    clearPoll()
    cancelInFlight()
  }
}, { immediate: true })

watch([activeScopeKey, () => props.program?.sessionGeneration?.value], () => {
  selectedSessionId.value = null
  if (props.active) void load()
})

onUnmounted(() => {
  clearPoll()
  cancelInFlight()
})

defineExpose({
  refresh: () => { void load() },
  getCopyPayload,
  summary,
  loading,
  canCopy,
  showBackButton,
  backToList,
  hasRunning,
  hasErrors,
})
</script>
