<template>
  <div class="shrink-0 px-4 py-2.5 border-b border-edge-subtle bg-surface-overlay/40 space-y-2">
    <div class="flex flex-wrap items-center gap-2">
      <span class="font-mono text-[13px] font-semibold text-content">
        {{ title }}
      </span>
      <span
        :class="[
          'px-1.5 py-0.5 rounded text-[10.5px] font-medium',
          sessionStatusBadgeClass(status),
        ]"
      >
        {{ sessionStatusLabel(status, true) }}
      </span>
      <span v-if="driver || model" class="font-mono text-[11px] text-content-secondary">
        {{ [driver, model].filter(Boolean).join(' · ') }}
      </span>
      <span class="flex-1" />
      <slot name="actions" />
      <button
        v-if="systemPrompt"
        type="button"
        class="text-[11px] text-content-tertiary hover:text-content px-2 py-0.5 rounded hover:bg-overlay-subtle"
        @click="showSystemPrompt = !showSystemPrompt"
      >
        {{ showSystemPrompt ? 'Hide system prompt' : 'System prompt' }}
      </button>
      <button
        v-if="runtimeSessions.length > 0"
        type="button"
        class="text-[11px] text-content-tertiary hover:text-content px-2 py-0.5 rounded hover:bg-overlay-subtle"
        @click="showVendorSessions = !showVendorSessions"
      >
        Vendor sessions ({{ runtimeSessions.length }})
      </button>
    </div>

    <!-- Collapsible system prompt -->
    <div
      v-if="showSystemPrompt && systemPrompt"
      class="rounded-md border border-edge-subtle bg-surface px-3 py-2 space-y-1"
      data-system-prompt
    >
      <div class="flex items-center justify-between">
        <span class="text-[10px] font-semibold uppercase tracking-wide text-content-muted">System prompt</span>
        <button
          type="button"
          class="text-[10.5px] text-content-muted hover:text-content"
          @click="copySystemPrompt"
        >
          {{ copiedPrompt ? 'Copied' : 'Copy' }}
        </button>
      </div>
      <div class="text-[11.5px] font-mono text-content-secondary whitespace-pre-wrap select-text max-h-40 overflow-y-auto">
        {{ systemPrompt }}
      </div>
    </div>

    <!-- Collapsible vendor RuntimeSession rows -->
    <div
      v-if="showVendorSessions && runtimeSessions.length > 0"
      class="rounded-md border border-edge-subtle bg-surface px-3 py-2 space-y-1 text-[11px] font-mono"
      data-vendor-sessions
    >
      <div
        v-for="rs in runtimeSessions"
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
        <span
          v-if="rs.vendor_session_id"
          class="text-content-muted truncate max-w-[260px]"
          :title="rs.vendor_session_id"
        >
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
        @click="emit('update:filter', opt.value)"
      >
        {{ opt.label }} <span class="font-mono tabular-nums opacity-75">({{ opt.count }})</span>
      </button>
      <span class="flex-1" />
      <button
        type="button"
        class="text-[11px] text-content-tertiary hover:text-content px-2 py-0.5 rounded hover:bg-overlay-subtle"
        @click="emit('toggle-expand-all')"
      >
        {{ allExpanded ? 'Collapse all' : 'Expand all' }}
      </button>
    </div>

    <slot name="notice" />
  </div>
</template>

<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import {
  formatTraceTime,
  sessionStatusBadgeClass,
  sessionStatusLabel,
  writeClipboard,
  type FluentTraceRuntimeSession,
} from '../../../utils/llmDebugTrace'

export interface TraceFilterOption {
  value: string
  label: string
  count: number
}

const props = withDefaults(defineProps<{
  title: string
  status: 'live' | 'ended' | 'unassigned'
  driver?: string | null
  model?: string | null
  systemPrompt?: string | null
  runtimeSessions?: FluentTraceRuntimeSession[]
  filter: string
  filterOptions: TraceFilterOption[]
  allExpanded: boolean
}>(), {
  driver: null,
  model: null,
  systemPrompt: null,
  runtimeSessions: () => [],
})

const emit = defineEmits<{
  (e: 'update:filter', value: string): void
  (e: 'toggle-expand-all'): void
}>()

const showSystemPrompt = ref(false)
const showVendorSessions = ref(false)
const copiedPrompt = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

async function copySystemPrompt() {
  if (!props.systemPrompt) return
  const ok = await writeClipboard(props.systemPrompt)
  if (ok) {
    copiedPrompt.value = true
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copiedPrompt.value = false }, 1500)
  }
}

onUnmounted(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
</script>
