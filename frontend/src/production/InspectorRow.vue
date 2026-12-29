<template>
  <div class="flex min-h-8 items-center gap-3 coarse:min-h-11">
    <span class="line-clamp-2 text-xs leading-4 text-content-secondary" :class="value != null ? 'w-[4.75rem] flex-none' : 'min-w-[4.75rem] max-w-[70%] flex-none'" :title="label">{{ label }}</span>
    <!-- A number: a slider for the reach, the value for the exact figure. -->
    <template v-if="value != null">
      <input
        v-if="slider && !isCoarsePointer"
        type="range"
        class="h-1 min-w-0 flex-1 cursor-pointer appearance-none rounded-full bg-overlay-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:cursor-not-allowed disabled:opacity-40 [&::-moz-range-thumb]:h-3.5 [&::-moz-range-thumb]:w-3.5 [&::-moz-range-thumb]:appearance-none [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-0 [&::-moz-range-thumb]:bg-accent [&::-webkit-slider-thumb]:h-3.5 [&::-webkit-slider-thumb]:w-3.5 [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full [&::-webkit-slider-thumb]:bg-accent"
        min="0"
        max="1"
        step="any"
        :value="toTrack(value)"
        :disabled="disabled"
        :aria-label="label"
        :aria-valuetext="format ? format(value) : String(value)"
        @input="onSlide"
        @change="emit('commit')"
        @keydown.left.right.up.down.prevent.stop="onKey"
        @keyup.left.right.up.down="emit('commit')"
      >
      <span v-else class="flex-1" />
      <div class="flex-none" :class="isCoarsePointer ? '' : 'rounded-md bg-field [&>span]:block [&>span]:min-w-[4.25rem] [&>span]:px-2 [&>span]:py-1'">
        <ScrubValue :model-value="value" :min="min" :max="max" :step="step" :label="label" :format="format" :disabled="disabled" :default-value="defaultValue" :non-default="changed" @update:model-value="emit('update', $event)" @commit="emit('commit')" />
      </div>
    </template>
    <div v-else class="flex min-w-0 flex-1 justify-end"><slot /></div>
    <ResetButton :shown="changed" :what="label" @reset="emit('reset')" />
  </div>
</template>

<script setup lang="ts">
// One property in the panel: its name, its control, and the way back to what
// the video's program says once it was changed by hand.
import ScrubValue from '../components/ui/ScrubValue.vue'
import { useViewport } from '../composables/useViewport'
import ResetButton from './ResetButton.vue'

const props = withDefaults(defineProps<{
  label: string
  /** Leave out to put a control of your own in the slot. */
  value?: number | null
  min?: number
  max?: number
  step?: number
  format?: (v: number) => string
  slider?: boolean
  /** The slider moves in equal ratios, for multipliers. */
  ratio?: boolean
  disabled?: boolean
  changed?: boolean
  defaultValue?: number
}>(), { value: null, min: 0, max: 1, step: 0.05, format: undefined, slider: true, ratio: false, disabled: false, changed: false, defaultValue: undefined })
const emit = defineEmits<{ update: [value: number]; /** Let go of: what comes next is another change. */ commit: []; reset: [] }>()
const { isCoarsePointer } = useViewport()

const clamp = (v: number) => Math.min(props.max, Math.max(props.min, v))
function toTrack(v: number) {
  const { min, max } = props
  if (max <= min) return 0
  return props.ratio ? Math.log(clamp(v) / min) / Math.log(max / min) : (clamp(v) - min) / (max - min)
}
function set(v: number) {
  const next = clamp(Math.round(v / props.step) * props.step)
  if (Math.abs(next - (props.value ?? 0)) > 1e-9) emit('update', next)
}
function onSlide(e: Event) {
  const k = Number((e.target as HTMLInputElement).value)
  const { min, max } = props
  set(props.ratio ? min * Math.pow(max / min, k) : min + k * (max - min))
}
function onKey(e: KeyboardEvent) {
  set((props.value ?? 0) + (e.key === 'ArrowLeft' || e.key === 'ArrowDown' ? -1 : 1) * props.step)
}
</script>
