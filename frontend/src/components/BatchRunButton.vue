<template>
  <div class="relative" ref="containerRef">
    <!-- Split button: main Run + caret -->
    <div
      class="flex rounded-md overflow-hidden bg-accent"
      :class="disabled ? 'opacity-50' : ''"
    >
      <!-- Main run button -->
      <button
        data-testid="tool-run-button"
        @click="emit('run')"
        :disabled="disabled"
        class="px-4 py-2 text-accent-on text-sm font-semibold transition-colors hover:bg-accent/90 disabled:cursor-not-allowed flex items-center justify-center gap-2"
        :class="disabled ? 'cursor-not-allowed' : 'cursor-pointer'"
      >
        <span>{{ mediaBatchCount ? 'Run Batch' : 'Run' }}</span>
        <!-- Batch count badge when >1, else the keyboard hint -->
        <span
          v-if="mediaBatchCount"
          class="font-mono tabular-nums text-[10px] bg-overlay-strong rounded px-1.5 py-px leading-none"
        >{{ mediaBatchCount }}{{ batchSize > 1 ? ` ×${batchSize}` : '' }}</span>
        <span
          v-else-if="batchSize > 1"
          class="font-mono tabular-nums text-[10px] bg-overlay-strong rounded px-1.5 py-px leading-none"
        >×{{ batchSize }}</span>
        <span v-else class="text-xs opacity-70 font-normal">{{ isMac ? '⌘↵' : 'Ctrl+↵' }}</span>
      </button>

      <!-- Caret: opens batch-size popover. Gone while results become
           versions: each run makes one result per input. -->
      <button
        v-if="!single"
        @click.stop="togglePopover"
        class="px-2 py-2 text-accent-on cursor-pointer transition-colors hover:bg-accent/90 flex items-center border-l border-edge-subtle"
        title="Batch size"
      >
        <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor"
             class="w-3 h-3 transition-transform" :class="showPopover ? 'rotate-180' : ''">
          <path stroke-linecap="round" stroke-linejoin="round" d="m19.5 8.25-7.5 7.5-7.5-7.5" />
        </svg>
      </button>
    </div>

    <!-- Batch-size popover -->
    <div
      v-if="showPopover"
      class="absolute left-0 mt-2 w-72 bg-surface border border-edge-subtle rounded-lg shadow-lg z-menu p-4"
      @click.stop
    >
      <div class="text-sm font-semibold text-content">{{ mediaBatchCount ? 'Repeat batch' : 'Batch size' }}</div>
      <p class="text-xs text-content-muted mb-3">
        {{ mediaBatchCount ? `Run the ${mediaBatchCount}-item batch this many times.` : 'Queue this many generations per run.' }}
      </p>

      <!-- One control row: segmented presets are the picker; stepper covers
           in-between values. Label sits above so nothing wraps. -->
      <div class="text-xs text-content-tertiary mb-1.5">{{ mediaBatchCount ? 'Batch repeats' : 'Images per run' }}</div>
      <div class="flex items-center gap-2">
        <div class="flex flex-1 bg-overlay-faint rounded-md p-0.5 gap-0.5">
          <button
            v-for="preset in PRESETS"
            :key="preset"
            @click="setSize(preset)"
            class="flex-1 h-7 rounded-[5px] text-xs font-semibold font-mono tabular-nums transition-colors cursor-pointer"
            :class="batchSize === preset
              ? 'bg-accent/15 text-accent-hi'
              : 'text-content-secondary hover:text-content'"
          >{{ preset }}</button>
        </div>
        <div class="flex items-center bg-overlay-subtle rounded-md overflow-hidden">
          <button
            @click="setSize(batchSize - 1)"
            :disabled="batchSize <= MIN"
            class="w-7 h-7 text-content-secondary leading-none transition-colors hover:bg-surface-hover hover:text-content disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
          >−</button>
          <input
            :value="batchSize"
            @change="commitInput"
            @keydown.enter="commitInput"
            type="number"
            :min="MIN" :max="MAX"
            class="w-9 h-7 bg-transparent text-content text-sm font-mono tabular-nums font-medium text-center focus:outline-none [appearance:textfield] [&::-webkit-outer-spin-button]:appearance-none [&::-webkit-inner-spin-button]:appearance-none"
          />
          <button
            @click="setSize(batchSize + 1)"
            :disabled="batchSize >= MAX"
            class="w-7 h-7 text-content-secondary leading-none transition-colors hover:bg-surface-hover hover:text-content disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
          >+</button>
        </div>
      </div>

      <p class="text-[11px] text-content-muted mt-3 leading-snug">
        <template v-if="mediaBatchCount">
          Each repeat runs all {{ mediaBatchCount }} batch items with the current settings.
        </template>
        <template v-else>
          Each image uses a fresh seed and appears with the others in this run's results.
        </template>
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { useLightDismiss } from '../composables/useLightDismiss'

const MIN = 1
const MAX = 8
const PRESETS = [1, 2, 4, 8]

interface Props {
  batchSize: number
  disabled?: boolean
  isMac?: boolean
  mediaBatchCount?: number
  /** One result per input (results become versions): no batch size. */
  single?: boolean
}
const props = withDefaults(defineProps<Props>(), {
  mediaBatchCount: 0,
})

const emit = defineEmits<{
  (e: 'run'): void
  (e: 'update:batchSize', value: number): void
}>()

const showPopover = ref(false)
const containerRef = ref<HTMLElement | null>(null)

function clamp(n: number) {
  if (!Number.isFinite(n)) return props.batchSize
  return Math.min(MAX, Math.max(MIN, Math.round(n)))
}

function setSize(n: number) {
  emit('update:batchSize', clamp(n))
}

function commitInput(event: Event) {
  const el = event.target as HTMLInputElement
  const next = clamp(Number(el.value))
  el.value = String(next)
  emit('update:batchSize', next)
}

function togglePopover() {
  showPopover.value = !showPopover.value
}

useLightDismiss({
  isOpen: () => showPopover.value,
  inside: () => [containerRef.value],
  close: () => { showPopover.value = false },
})
</script>
