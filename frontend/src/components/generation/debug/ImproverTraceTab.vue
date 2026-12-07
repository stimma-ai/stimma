<template>
  <div class="flex-1 min-h-0 flex flex-col" data-improver-trace-tab>
    <div v-if="error" class="mx-4 mt-2 mb-3 rounded-md bg-red-500/10 px-3 py-2 text-[12px] text-red-400">
      {{ error }}
    </div>
    <div
      v-else-if="loading && !trace"
      class="flex-1 flex items-center justify-center gap-2 text-[12px] text-content-secondary border-t border-edge-subtle"
    >
      <Spinner size="sm" /> Loading Prompt Improver history…
    </div>
    <div
      v-else-if="!scopeKey"
      class="flex-1 flex flex-col items-center justify-center gap-1.5 px-6 text-center border-t border-edge-subtle"
    >
      <div class="text-[13px] font-medium text-content-secondary">No tab scope bound</div>
      <div class="text-[12px] text-content-muted max-w-md">
        This tool view doesn’t have a scope key yet.
      </div>
    </div>
    <div
      v-else-if="trace && trace.calls.length === 0"
      class="flex-1 flex flex-col items-center justify-center gap-2 px-6 text-center border-t border-edge-subtle"
      data-improver-empty
    >
      <div class="text-[13px] font-medium text-content-secondary">No Prompt Improver calls recorded for this tab yet</div>
      <div class="text-[12px] text-content-muted max-w-md">
        Standalone Improve, Translate, and Ideogram JSON calls (for example in Direct mode or without a Fluent session)
        will appear here with their prompts, responses, models, and timings.
      </div>
      <div class="mt-1 font-mono text-[11px] text-content-muted">scope: {{ trace.scope_key }}</div>
    </div>

    <div v-else-if="trace" class="flex-1 min-h-0 flex flex-col border-t border-edge-subtle">
      <!-- Filter & summary bar -->
      <div class="shrink-0 px-4 py-2.5 border-b border-edge-subtle bg-surface-overlay/40 flex flex-wrap items-center gap-1.5">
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
          @click="filter = opt.value as ImproverFilter"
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

      <!-- Newest-first call cards -->
      <div class="flex-1 min-h-0 overflow-y-auto overscroll-contain px-4 py-3 space-y-2.5" data-improver-list>
        <div v-if="filteredCalls.length === 0" class="py-10 text-center text-[12px] text-content-muted">
          No calls match the current filter.
        </div>

        <TraceCallCard
          v-for="call in filteredCalls"
          :key="call.call_id"
          :call-id="call.call_id"
          call-kind="improver"
          :expanded="isExpanded(call.call_id)"
          :preview="previewText(call.response_text || call.input_prompt || call.request_text)"
          :error="call.error"
          :error-code="call.error_code"
          :duration-ms="call.duration_ms"
          :started-at="call.started_at"
          @toggle="toggleExpanded(call.call_id)"
        >
          <template #header-badges>
            <span :class="improverOpBadge(call.op).className">
              {{ improverOpBadge(call.op).label }}
            </span>
            <span class="text-[12.5px] font-medium text-content truncate max-w-[300px]">
              {{ call.label }}
            </span>
            <span
              v-if="call.level"
              class="font-mono text-[10px] px-1.5 py-px rounded bg-overlay-subtle text-content-tertiary"
            >
              {{ call.level }}
            </span>
            <span
              v-if="call.mode"
              class="font-mono text-[10px] px-1.5 py-px rounded bg-overlay-subtle text-content-tertiary"
            >
              {{ call.mode }}
            </span>
            <span
              v-if="call.target_language"
              class="font-mono text-[10px] px-1.5 py-px rounded bg-sky-500/10 text-sky-600 dark:text-sky-400"
            >
              → {{ call.target_language }}
            </span>
            <span
              v-if="call.attempt > 1"
              class="font-mono text-[10px] px-1.5 py-px rounded bg-amber-500/15 text-amber-600 dark:text-amber-400"
            >
              attempt #{{ call.attempt }}
            </span>
            <span
              v-if="call.image_count > 0"
              class="font-mono text-[10px] px-1 py-px rounded bg-overlay-subtle text-content-tertiary"
            >
              {{ call.image_count }} img
            </span>
            <span :class="statusBadgeClass(call.status)">
              {{ call.status }}
            </span>
            <span
              v-if="call.model || call.provider"
              class="font-mono text-[10px] text-content-muted truncate max-w-[200px]"
            >
              {{ [call.provider, call.model].filter(Boolean).join(' · ') }}
            </span>
          </template>

          <template #meta>
            <span>id: {{ call.call_id }}</span>
            <span v-if="call.driver">driver: {{ call.driver }}</span>
            <span v-if="call.provider">provider: {{ call.provider }}</span>
            <span v-if="call.model">model: {{ call.model }}</span>
            <span v-if="call.target_model">target: {{ call.target_model }}</span>
            <span v-if="call.mode">mode: {{ call.mode }}</span>
            <span v-if="call.level">level: {{ call.level }}</span>
            <span v-if="call.duration_ms !== null">duration: {{ formatDuration(call.duration_ms) }}</span>
            <button
              type="button"
              class="ml-auto text-[10.5px] font-sans text-content-tertiary hover:text-content px-1.5 py-0.5 rounded hover:bg-overlay-subtle"
              @click.stop="copyCallJson(call)"
            >
              {{ copiedCallId === call.call_id ? 'Copied JSON' : 'Copy call JSON' }}
            </button>
          </template>

          <TraceTextSection
            v-if="call.input_prompt"
            label="Input prompt"
            :text="call.input_prompt"
            max-height-class="max-h-48"
          />

          <TraceTextSection
            v-if="call.system_prompt"
            label="System prompt"
            :text="call.system_prompt"
            max-height-class="max-h-48"
            collapsible
            :default-open="false"
          />

          <TraceTextSection
            v-if="call.request_text && call.request_text !== call.input_prompt"
            label="Request sent to LLM"
            :text="call.request_text"
            max-height-class="max-h-56"
          />

          <TraceTextSection
            v-if="call.response_text !== null"
            label="Output prompt"
            :text="call.response_text"
            max-height-class="max-h-64"
            tone="emphasis"
          />

          <TraceTextSection
            v-if="call.raw_response_text && call.raw_response_text !== call.response_text"
            label="Raw LLM response"
            :text="call.raw_response_text"
            max-height-class="max-h-56"
            collapsible
            :default-open="false"
          />
        </TraceCallCard>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import Spinner from '../../ui/Spinner.vue'
import TraceCallCard from './TraceCallCard.vue'
import TraceTextSection from './TraceTextSection.vue'
import type { TraceFilterOption } from './TraceSessionHeader.vue'
import { fetchImproverTrace } from '../../../utils/llmDebugApi'
import {
  filterImproverCalls,
  formatDuration,
  improverOpBadge,
  previewText,
  statusBadgeClass,
  writeClipboard,
  type ImproverFilter,
  type ImproverTraceCall,
  type ImproverTraceResponse,
} from '../../../utils/llmDebugTrace'

const props = defineProps<{
  active: boolean
  scopeKey?: string | null
  profileId?: string | null
}>()

const trace = ref<ImproverTraceResponse | null>(null)
const loading = ref(false)
const error = ref('')
const filter = ref<ImproverFilter>('all')
const expanded = ref<Record<string, boolean>>({})
const copiedCallId = ref<string | null>(null)

let abortController: AbortController | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null
let copiedTimer: ReturnType<typeof setTimeout> | null = null

const filteredCalls = computed(() =>
  trace.value ? filterImproverCalls(trace.value.calls, filter.value) : [],
)

const summary = computed(() => {
  if (!props.scopeKey) return ''
  if (!trace.value) return props.scopeKey
  const total = trace.value.total_count
  const err = trace.value.error_count
  return `${props.scopeKey} · ${total} ${total === 1 ? 'call' : 'calls'}${err > 0 ? ` · ${err} err` : ''}`
})

const hasRunning = computed(() => (trace.value?.running_count ?? 0) > 0)
const hasErrors = computed(() => (trace.value?.error_count ?? 0) > 0)
const canCopy = computed(() => Boolean(trace.value))
const showBackButton = computed(() => false)

const filterOptions = computed<TraceFilterOption[]>(() => {
  const calls = trace.value?.calls ?? []
  return [
    { value: 'all', label: 'All', count: calls.length },
    { value: 'improve', label: 'Improve', count: filterImproverCalls(calls, 'improve').length },
    { value: 'translate', label: 'Translate', count: filterImproverCalls(calls, 'translate').length },
    { value: 'ideogram', label: 'Ideogram', count: filterImproverCalls(calls, 'ideogram').length },
    { value: 'error', label: 'Errors', count: filterImproverCalls(calls, 'error').length },
  ]
})

const visibleCallIds = computed(() => filteredCalls.value.map((c) => c.call_id))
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

function backToList() {
  // Single-pane layout; no back navigation needed
}

async function copyCallJson(call: ImproverTraceCall) {
  const ok = await writeClipboard(JSON.stringify(call, null, 2))
  if (ok) {
    copiedCallId.value = call.call_id
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copiedCallId.value = null }, 1500)
  }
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
    const got = await fetchImproverTrace(props.scopeKey, props.profileId, controller.signal)
    if (abortController !== controller) return
    trace.value = got
    if (got && got.running_count > 0 && props.active) {
      pollTimer = setTimeout(() => { void load(true) }, 2000)
    }
  } catch (e: any) {
    if (e?.name === 'AbortError' || e?.name === 'CanceledError' || e?.code === 'ERR_CANCELED') {
      return
    }
    if (abortController !== controller) return
    error.value = e?.response?.data?.detail?.message
      || e?.response?.data?.detail
      || e?.message
      || 'Couldn’t load Prompt Improver history.'
  } finally {
    if (abortController === controller) {
      abortController = null
      loading.value = false
    }
  }
}

function getCopyPayload(): unknown | null {
  if (!trace.value) return null
  return {
    scope_key: trace.value.scope_key,
    filter: filter.value,
    total_count: filteredCalls.value.length,
    calls: filteredCalls.value,
  }
}

watch(() => props.active, (isActive) => {
  if (isActive) {
    void load()
  } else {
    clearPoll()
    cancelInFlight()
  }
}, { immediate: true })

watch(() => props.scopeKey, () => {
  if (props.active) void load()
})

onUnmounted(() => {
  clearPoll()
  cancelInFlight()
  if (copiedTimer) clearTimeout(copiedTimer)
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
