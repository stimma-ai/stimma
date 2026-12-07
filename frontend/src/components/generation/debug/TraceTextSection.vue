<template>
  <div class="space-y-1">
    <div class="flex items-center justify-between gap-2">
      <div class="flex items-center gap-1.5 min-w-0">
        <button
          v-if="collapsible"
          type="button"
          class="inline-flex items-center gap-1 text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary hover:text-content transition-colors"
          :aria-expanded="isOpen"
          @click="isOpen = !isOpen"
        >
          <Caret :open="isOpen" class="opacity-70 shrink-0" />
          <span>{{ label }}</span>
        </button>
        <span
          v-else
          class="text-[10.5px] font-semibold uppercase tracking-wide text-content-tertiary"
        >
          {{ label }}
        </span>
        <span
          v-if="badge"
          class="font-mono text-[10px] px-1.5 py-px rounded bg-overlay-subtle text-content-muted"
        >
          {{ badge }}
        </span>
      </div>
      <button
        type="button"
        class="text-[10.5px] text-content-muted hover:text-content shrink-0 transition-colors"
        @click="copy"
      >
        {{ copied ? 'Copied' : 'Copy' }}
      </button>
    </div>
    <pre
      v-if="!collapsible || isOpen"
      :class="[
        'rounded-md border border-edge-subtle bg-surface px-2.5 py-2 text-[11.5px] font-mono whitespace-pre-wrap break-words overflow-y-auto select-text',
        maxHeightClass,
        tone === 'emphasis' ? 'text-content' : 'text-content-secondary',
      ]"
    >{{ text }}</pre>
  </div>
</template>

<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import Caret from '../../ui/Caret.vue'
import { writeClipboard } from '../../../utils/llmDebugTrace'

const props = withDefaults(defineProps<{
  label: string
  text: string
  badge?: string | null
  maxHeightClass?: string
  tone?: 'default' | 'emphasis'
  collapsible?: boolean
  defaultOpen?: boolean
}>(), {
  badge: null,
  maxHeightClass: 'max-h-56',
  tone: 'default',
  collapsible: false,
  defaultOpen: true,
})

const isOpen = ref(props.defaultOpen)
const copied = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

async function copy() {
  if (!props.text) return
  const ok = await writeClipboard(props.text)
  if (ok) {
    copied.value = true
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copied.value = false }, 1500)
  }
}

onUnmounted(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
</script>
