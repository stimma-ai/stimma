<template>
  <div class="flex-1 min-h-0 flex flex-col" data-agent-trace-tab>
    <div v-if="error" class="mx-4 mt-2 mb-3 rounded-md bg-red-500/10 px-3 py-2 text-[12px] text-red-400">
      {{ error }}
    </div>
    <div
      v-else-if="loading && !trace"
      class="flex-1 flex items-center justify-center gap-2 text-[12px] text-content-secondary border-t border-edge-subtle"
    >
      <Spinner size="sm" /> Loading ToolView Agent history…
    </div>
    <div
      v-else-if="!scopeKey"
      class="flex-1 flex flex-col items-center justify-center gap-1.5 px-6 text-center border-t border-edge-subtle"
    >
      <div class="text-[13px] font-medium text-content-secondary">No agent scope bound to this tab</div>
      <div class="text-[12px] text-content-muted max-w-md">
        This tool view doesn’t have a tab scope key yet.
      </div>
    </div>
    <div
      v-else-if="trace && trace.sessions.length === 0"
      class="flex-1 flex flex-col items-center justify-center gap-2 px-6 text-center border-t border-edge-subtle"
      data-agent-empty
    >
      <div class="text-[13px] font-medium text-content-secondary">No ToolView Agent turns recorded for this tab yet</div>
      <div class="text-[12px] text-content-muted max-w-md">
        Send a message in the Agent composer to inspect its system prompt, turn-by-turn editor context,
        tool calls, arguments, results, and timings here.
      </div>
      <div class="mt-1 font-mono text-[11px] text-content-muted">scope: {{ trace.scope_key }}</div>
    </div>

    <div v-else-if="trace" class="flex-1 min-h-0 flex border-t border-edge-subtle">
      <TraceSessionSidebar
        v-show="!isCompact || !paneDetail"
        :items="sidebarItems"
        :selected-session-id="selectedSession?.session_id ?? null"
        aria-label="ToolView Agent sessions"
        @select="selectSession"
      />

      <section
        v-show="!isCompact || paneDetail"
        class="flex-1 min-w-0 flex flex-col overflow-hidden"
      >
        <template v-if="selectedSession">
          <TraceSessionHeader
            :title="`Chat #${selectedSession.chat_id}`"
            :status="selectedSession.status"
            :driver="selectedSession.driver"
            :model="selectedSession.model"
            :system-prompt="trace.system_prompt"
            :runtime-sessions="selectedSession.runtime_sessions"
            :filter="filter"
            :filter-options="filterOptions"
            :all-expanded="allExpanded"
            @update:filter="(v) => { filter = v as AgentTurnFilter }"
            @toggle-expand-all="toggleExpandAll"
          >
            <template #actions>
              <button
                v-if="agent && selectedSession.status === 'live'"
                type="button"
                class="text-[11px] text-content-tertiary hover:text-red-400 px-2 py-0.5 rounded hover:bg-red-500/10 transition-colors disabled:opacity-40"
                :disabled="clearing || Boolean(agent.running.value)"
                title="End and clear the live ToolView Agent conversation"
                @click="clearLiveConversation"
              >
                {{ clearing ? 'Clearing…' : 'Clear conversation' }}
              </button>
            </template>
          </TraceSessionHeader>

          <!-- Turn-by-turn spine -->
          <div class="flex-1 min-h-0 overflow-y-auto overscroll-contain px-4 py-3" data-agent-timeline>
            <div v-if="filteredTurns.length === 0" class="py-10 text-center text-[12px] text-content-muted">
              No turns match the current filter.
            </div>

            <div v-else class="relative pl-5 space-y-3.5">
              <div class="absolute left-[7px] top-2 bottom-2 w-[2px] bg-edge-subtle rounded-full" aria-hidden="true" />

              <div v-for="turn in filteredTurns" :key="turn.turn_id" class="relative" data-agent-turn>
                <span
                  :class="[
                    'absolute -left-5 top-2.5 w-3.5 h-3.5 rounded-full border-2 bg-surface flex items-center justify-center',
                    isErrorStatus(turn.status)
                      ? 'border-red-500'
                      : turn.status === 'running'
                        ? 'border-amber-500'
                        : 'border-purple-500',
                  ]"
                  aria-hidden="true"
                >
                  <span
                    :class="[
                      'w-1.5 h-1.5 rounded-full',
                      isErrorStatus(turn.status)
                        ? 'bg-red-500'
                        : turn.status === 'running'
                          ? 'bg-amber-500 animate-pulse'
                          : 'bg-purple-500',
                    ]"
                  />
                </span>

                <TraceCallCard
                  :call-id="turn.turn_id"
                  call-kind="agent_turn"
                  :expanded="isExpanded(turn.turn_id)"
                  :preview="turnPreview(turn)"
                  :error="turn.error"
                  :error-code="turn.error_code"
                  :duration-ms="turn.duration_ms"
                  :started-at="turn.started_at"
                  @toggle="toggleExpanded(turn.turn_id)"
                >
                  <template #header-badges>
                    <span class="px-1.5 py-0.5 rounded bg-purple-500/15 text-purple-600 dark:text-purple-400 font-mono text-[10.5px] font-semibold shrink-0">
                      Turn {{ turn.turn_index }}
                    </span>
                    <span class="text-[12.5px] font-medium text-content truncate max-w-[360px]">
                      {{ previewText(turn.user_text, 90) || '(empty message)' }}
                    </span>
                    <span
                      v-if="turn.tool_calls.length > 0"
                      class="font-mono text-[10px] px-1.5 py-px rounded bg-sky-500/15 text-sky-600 dark:text-sky-400 shrink-0"
                    >
                      {{ turn.tool_calls.length }} {{ turn.tool_calls.length === 1 ? 'tool' : 'tools' }}
                    </span>
                    <span :class="statusBadgeClass(turn.status)">
                      {{ turn.status }}
                    </span>
                    <span
                      v-if="turn.refused"
                      class="font-mono text-[10px] px-1.5 py-px rounded bg-amber-500/15 text-amber-600 dark:text-amber-400 shrink-0"
                    >
                      refused
                    </span>
                    <span
                      v-if="turn.source === 'db'"
                      class="font-mono text-[10px] px-1 py-px rounded bg-overlay-subtle text-content-muted"
                      title="Loaded from persisted chat history"
                    >DB</span>
                  </template>

                  <template #meta>
                    <span>id: {{ turn.turn_id }}</span>
                    <span v-if="turn.driver">driver: {{ turn.driver }}</span>
                    <span v-if="turn.model">model: {{ turn.model }}</span>
                    <span
                      v-if="turn.vendor_session_id"
                      class="truncate max-w-[240px]"
                      :title="turn.vendor_session_id"
                    >vendor: {{ turn.vendor_session_id }}</span>
                    <span>source: {{ turn.source }}</span>
                    <span v-if="turn.duration_ms !== null">duration: {{ formatDuration(turn.duration_ms) }}</span>
                  </template>

                  <TraceTextSection
                    v-if="turn.user_text"
                    label="User message"
                    :text="turn.user_text"
                    max-height-class="max-h-40"
                    tone="emphasis"
                  />

                  <TraceTextSection
                    v-if="turn.model_text && turn.model_text !== turn.user_text"
                    label="Model input (with hand edits)"
                    :text="turn.model_text"
                    max-height-class="max-h-48"
                  />

                  <TraceTextSection
                    v-if="turn.context_text"
                    label="Editor context"
                    badge="system-reminder"
                    :text="turn.context_text"
                    max-height-class="max-h-56"
                    collapsible
                    :default-open="false"
                  />

                  <!-- Structured tool calls & results -->
                  <div v-if="turn.tool_calls.length > 0" class="space-y-2" data-agent-tool-calls>
                    <div class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary">
                      Tool calls ({{ turn.tool_calls.length }})
                    </div>
                    <div
                      v-for="tc in turn.tool_calls"
                      :key="tc.tool_call_id"
                      class="rounded-md border border-edge-subtle bg-surface/80 p-2.5 space-y-2"
                      data-agent-tool-call
                    >
                      <div class="flex flex-wrap items-center gap-1.5 text-[11px] font-mono">
                        <span class="px-1.5 py-0.5 rounded bg-purple-500/15 text-purple-600 dark:text-purple-300 font-semibold">
                          {{ tc.name }}
                        </span>
                        <span class="text-[10px] text-content-muted truncate max-w-[200px]" :title="tc.tool_call_id">
                          {{ tc.tool_call_id }}
                        </span>
                        <span
                          v-if="tc.is_error"
                          class="px-1.5 py-px rounded bg-red-500/15 text-red-500 dark:text-red-400 text-[10px]"
                        >
                          error
                        </span>
                        <span class="flex-1" />
                        <span v-if="tc.duration_ms !== null" class="text-[10.5px] text-content-muted tabular-nums">
                          {{ formatDuration(tc.duration_ms) }}
                        </span>
                        <span v-if="tc.started_at" class="text-[10.5px] text-content-muted tabular-nums">
                          {{ formatTraceTime(tc.started_at) }}
                        </span>
                      </div>

                      <TraceTextSection
                        label="Arguments"
                        :text="formatToolArgs(tc)"
                        max-height-class="max-h-40"
                      />

                      <TraceTextSection
                        v-if="tc.result !== null"
                        label="Result"
                        :text="tc.result"
                        max-height-class="max-h-48"
                        :tone="tc.is_error ? 'default' : 'emphasis'"
                      />
                    </div>
                  </div>

                  <TraceTextSection
                    v-if="turn.response_text !== null"
                    label="Assistant reply"
                    :text="turn.response_text"
                    max-height-class="max-h-64"
                    tone="emphasis"
                  />
                </TraceCallCard>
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
import type { PromptEditorAgent } from '../../../composables/promptEditorAgentKey'
import { fetchAgentTrace } from '../../../utils/llmDebugApi'
import {
  filterAgentTurns,
  formatDuration,
  formatToolArgs,
  formatTraceTime,
  isErrorStatus,
  previewText,
  statusBadgeClass,
  type AgentTraceResponse,
  type AgentTraceSession,
  type AgentTraceTurn,
  type AgentTurnFilter,
  type DebugSessionSidebarItem,
} from '../../../utils/llmDebugTrace'

const props = defineProps<{
  active: boolean
  scopeKey?: string | null
  profileId?: string | null
  agent?: PromptEditorAgent | null
}>()

const { isCompact } = useViewport()

const trace = ref<AgentTraceResponse | null>(null)
const loading = ref(false)
const clearing = ref(false)
const error = ref('')
const selectedSessionId = ref<string | null>(null)
const filter = ref<AgentTurnFilter>('all')
const expanded = ref<Record<string, boolean>>({})
const paneDetail = ref(false)

let abortController: AbortController | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null

const selectedSession = computed<AgentTraceSession | null>(() => {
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
      `${s.turn_count} ${s.turn_count === 1 ? 'turn' : 'turns'}`,
      `${s.tool_call_count} ${s.tool_call_count === 1 ? 'tool' : 'tools'}`,
    ],
    errorCount: s.error_count,
    driver: s.driver,
    model: s.model,
    createdAt: s.created_at,
    endedAt: s.ended_at,
  })),
)

const filteredTurns = computed(() =>
  selectedSession.value ? filterAgentTurns(selectedSession.value.turns, filter.value) : [],
)

const totalTurns = computed(() =>
  (trace.value?.sessions || []).reduce((acc, s) => acc + s.turn_count, 0),
)
const totalToolCalls = computed(() =>
  (trace.value?.sessions || []).reduce((acc, s) => acc + s.tool_call_count, 0),
)

const summary = computed(() => {
  if (!props.scopeKey) return ''
  if (!trace.value) return props.scopeKey
  const sc = trace.value.sessions.length
  return `${props.scopeKey} · ${sc} ${sc === 1 ? 'session' : 'sessions'} · ${totalTurns.value} ${totalTurns.value === 1 ? 'turn' : 'turns'} · ${totalToolCalls.value} ${totalToolCalls.value === 1 ? 'tool' : 'tools'}`
})

const hasRunning = computed(() =>
  Boolean(props.agent?.running.value) || (trace.value?.sessions ?? []).some((s) => s.running_count > 0),
)
const hasErrors = computed(() => (trace.value?.sessions ?? []).some((s) => s.error_count > 0))
const canCopy = computed(() => Boolean(trace.value))
const showBackButton = computed(() => isCompact.value && paneDetail.value)

const filterOptions = computed<TraceFilterOption[]>(() => {
  const s = selectedSession.value
  const turns = s?.turns ?? []
  const withTools = turns.filter((t) => (t.tool_calls?.length ?? 0) > 0).length
  const withErrors = filterAgentTurns(turns, 'error').length
  return [
    { value: 'all', label: 'All', count: turns.length },
    { value: 'tools', label: 'With tools', count: withTools },
    { value: 'error', label: 'Errors', count: withErrors },
  ]
})

const visibleTurnIds = computed(() => filteredTurns.value.map((t) => t.turn_id))
const allExpanded = computed(() =>
  visibleTurnIds.value.length > 0 && visibleTurnIds.value.every((id) => !!expanded.value[id]),
)

function isExpanded(turnId: string): boolean {
  return !!expanded.value[turnId]
}

function toggleExpanded(turnId: string) {
  expanded.value = { ...expanded.value, [turnId]: !expanded.value[turnId] }
}

function toggleExpandAll() {
  const nextVal = !allExpanded.value
  const next = { ...expanded.value }
  for (const id of visibleTurnIds.value) next[id] = nextVal
  expanded.value = next
}

function selectSession(sessionId: string) {
  selectedSessionId.value = sessionId
  paneDetail.value = true
}

function backToList() {
  paneDetail.value = false
}

function turnPreview(turn: AgentTraceTurn): string {
  if (turn.response_text) return previewText(turn.response_text)
  if (turn.tool_calls.length > 0) {
    const names = turn.tool_calls.map((tc) => tc.name).join(', ')
    return `tools: ${names}`
  }
  return previewText(turn.user_text)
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
  if (!props.scopeKey) {
    trace.value = null
    error.value = ''
    return
  }

  const controller = new AbortController()
  abortController = controller
  if (!silent) loading.value = true
  error.value = ''
  try {
    const got = await fetchAgentTrace(props.scopeKey, props.profileId, controller.signal)
    if (abortController !== controller) return
    trace.value = got
    if (got && got.sessions.length > 0) {
      const stillPresent = selectedSessionId.value
        && got.sessions.some((s) => s.session_id === selectedSessionId.value)
      if (!stillPresent) {
        const live = got.sessions.find((s) => s.status === 'live')
        selectedSessionId.value = (live ?? got.sessions[0]).session_id
      }
      const anyRunning = Boolean(props.agent?.running.value)
        || got.sessions.some((s) => s.running_count > 0)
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
      || 'Couldn’t load ToolView Agent history.'
  } finally {
    if (abortController === controller) {
      abortController = null
      loading.value = false
    }
  }
}

async function clearLiveConversation() {
  if (!props.agent || clearing.value) return
  clearing.value = true
  try {
    await props.agent.clearHistory()
    selectedSessionId.value = null
    await load()
  } finally {
    clearing.value = false
  }
}

function getCopyPayload(): unknown | null {
  if (!trace.value) return null
  return selectedSession.value
    ? { scope_key: trace.value.scope_key, session: selectedSession.value }
    : trace.value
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

watch(() => props.scopeKey, () => {
  selectedSessionId.value = null
  if (props.active) void load()
})

watch(
  [() => props.agent?.messages.value.length, () => props.agent?.running.value],
  () => {
    if (props.active) void load(true)
  },
)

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
