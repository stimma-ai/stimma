<template>
  <nav
    class="w-72 compact:w-full shrink-0 overflow-y-auto overscroll-contain border-r border-edge-subtle compact:border-r-0 py-2"
    :aria-label="ariaLabel"
  >
    <div class="px-3 pb-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-content-muted">
      Sessions ({{ items.length }})
    </div>
    <button
      v-for="item in items"
      :key="item.sessionId"
      type="button"
      data-session-row
      :data-session-id="item.sessionId"
      :data-session-status="item.status"
      :class="[
        'w-full text-left px-3 py-2 coarse:py-3 border-l-2 transition-colors',
        selectedSessionId === item.sessionId
          ? 'bg-selection/15 border-accent text-content'
          : 'border-transparent text-content-secondary hover:bg-overlay-subtle hover:text-content',
      ]"
      @click="emit('select', item.sessionId)"
    >
      <div class="flex items-center gap-1.5">
        <span
          :class="[
            'inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0',
            sessionStatusBadgeClass(item.status),
          ]"
        >
          <span v-if="item.status === 'live'" class="w-1.5 h-1.5 rounded-full bg-emerald-500" />
          {{ sessionStatusLabel(item.status) }}
        </span>
        <span class="font-mono text-[12px] font-medium truncate">
          {{ item.chatId !== null ? `Chat #${item.chatId}` : 'Unassigned' }}
        </span>
        <span class="flex-1" />
        <Spinner v-if="item.runningCount > 0" size="sm" />
      </div>
      <div class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] font-mono tabular-nums text-content-muted">
        <template v-for="(part, idx) in item.statsParts" :key="idx">
          <span v-if="idx > 0">·</span>
          <span>{{ part }}</span>
        </template>
        <span v-if="item.errorCount > 0" class="text-red-400">· {{ item.errorCount }} err</span>
      </div>
      <div v-if="item.driver || item.model" class="mt-0.5 text-[10.5px] font-mono text-content-tertiary truncate">
        {{ [item.driver, item.model].filter(Boolean).join(' · ') }}
      </div>
      <div v-if="item.createdAt" class="mt-0.5 text-[10px] text-content-muted tabular-nums">
        {{ formatTraceTimestamp(item.createdAt) }}
        <template v-if="item.endedAt"> → {{ formatTraceTime(item.endedAt) }}</template>
      </div>
    </button>
  </nav>
</template>

<script setup lang="ts">
import Spinner from '../../ui/Spinner.vue'
import {
  formatTraceTime,
  formatTraceTimestamp,
  sessionStatusBadgeClass,
  sessionStatusLabel,
  type DebugSessionSidebarItem,
} from '../../../utils/llmDebugTrace'

withDefaults(defineProps<{
  items: DebugSessionSidebarItem[]
  selectedSessionId: string | null
  ariaLabel?: string
}>(), {
  ariaLabel: 'Sessions',
})

const emit = defineEmits<{ (e: 'select', sessionId: string): void }>()
</script>
