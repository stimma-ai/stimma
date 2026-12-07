<template>
  <div
    :class="[
      'rounded-lg border overflow-hidden',
      tone === 'fork'
        ? 'border-sky-500/25 bg-sky-500/[0.04]'
        : 'border-edge-subtle bg-surface',
    ]"
    data-trace-call
    :data-call-kind="callKind"
    :data-call-id="callId"
  >
    <button
      type="button"
      :class="[
        'w-full text-left px-3 py-2 flex flex-wrap items-center gap-1.5 transition-colors',
        tone === 'fork' ? 'hover:bg-sky-500/[0.08]' : 'hover:bg-overlay-subtle/60',
      ]"
      :aria-expanded="expanded"
      @click="emit('toggle')"
    >
      <Caret :open="expanded" class="opacity-70 shrink-0" />
      <slot name="header-badges" />
      <span class="flex-1" />
      <span class="font-mono text-[10.5px] tabular-nums text-content-muted">
        {{ formatDuration(durationMs) }}
      </span>
      <span class="font-mono text-[10.5px] tabular-nums text-content-muted">
        {{ formatTraceTime(startedAt) }}
      </span>
    </button>

    <!-- Collapsed preview -->
    <div
      v-if="!expanded"
      class="px-3 pb-2 -mt-0.5 text-[11.5px] font-mono truncate"
      :class="error ? 'text-red-400' : 'text-content-muted'"
    >
      {{ error || preview || '—' }}
    </div>

    <!-- Expanded details -->
    <div
      v-else
      :class="[
        'border-t px-3 py-2.5 space-y-2.5',
        tone === 'fork'
          ? 'border-sky-500/20 bg-surface/75'
          : 'border-edge-subtle bg-surface-overlay/30',
      ]"
      data-call-details
    >
      <div
        v-if="$slots.meta"
        class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] font-mono text-content-muted"
      >
        <slot name="meta" />
      </div>

      <slot name="submeta" />

      <div
        v-if="error"
        class="rounded-md bg-red-500/10 border border-red-500/20 px-2.5 py-1.5 text-[11.5px] text-red-400 font-mono whitespace-pre-wrap"
      >
        <strong v-if="errorCode">[{{ errorCode }}] </strong>{{ error }}
      </div>

      <slot />
    </div>
  </div>
</template>

<script setup lang="ts">
import Caret from '../../ui/Caret.vue'
import { formatDuration, formatTraceTime } from '../../../utils/llmDebugTrace'

withDefaults(defineProps<{
  callId: string
  callKind?: string
  tone?: 'default' | 'fork'
  expanded: boolean
  preview?: string | null
  error?: string | null
  errorCode?: string | null
  durationMs?: number | null
  startedAt?: string | null
}>(), {
  callKind: 'call',
  tone: 'default',
  preview: null,
  error: null,
  errorCode: null,
  durationMs: null,
  startedAt: null,
})

const emit = defineEmits<{ (e: 'toggle'): void }>()
</script>
