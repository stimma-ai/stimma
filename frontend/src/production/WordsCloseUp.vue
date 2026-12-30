<template>
  <!-- What is said around a dragged edge, large enough to read whatever the zoom. -->
  <Teleport to="body">
    <div
      class="pointer-events-none fixed z-menu overflow-hidden rounded-lg border border-edge-strong bg-surface-raised shadow-xl"
      :style="{ left: left + 'px', top: y + 'px', width: width + 'px', transform: 'translateY(calc(-100% - 8px))' }"
      data-testid="production-words-closeup"
    >
      <div class="flex h-6 items-center justify-between gap-2 px-2.5 text-[12px] font-medium" :class="stop ? 'text-content' : 'text-content-secondary'">
        <span class="truncate" data-testid="production-words-label">{{ label }}</span>
        <span class="flex-none font-mono text-[11px] font-normal tabular-nums text-content-tertiary">{{ formatClock(t, true) }}</span>
      </div>
      <div v-for="line in drawn" :key="line.id" class="relative h-[42px] overflow-hidden border-t border-edge-subtle">
        <svg class="absolute inset-x-0 bottom-0 w-full text-accent/45" :viewBox="`0 0 ${width} 14`" height="14" preserveAspectRatio="none" aria-hidden="true"><path :d="line.wave" fill="currentColor" /></svg>
        <template v-for="{ w, left: at } in line.written" :key="w.key">
          <i v-if="on(w, 'before')" class="absolute bottom-0 top-1 rounded-l bg-selection/50" :style="{ left: mid + 'px', width: Math.max(0, from(w) - mid) + 'px' }" />
          <i v-if="on(w, 'after')" class="absolute bottom-0 top-1 rounded-r bg-selection/50" :style="{ left: px(w.end) + 'px', width: Math.max(2, mid - px(w.end)) + 'px' }" />
          <i class="absolute bottom-0 top-1 w-px bg-content/25" :style="{ left: from(w) + 'px' }" />
          <span
            class="absolute top-1 h-[22px] whitespace-nowrap rounded-r px-1 text-[13px] leading-[22px]"
            :class="[
              on(w, 'word') ? 'bg-selection font-medium text-accent-on' : t >= w.at && t < w.end ? 'text-content' : 'text-content-secondary',
              stop?.word?.key === w.key ? 'z-10' : '',
              w.sure ? '' : 'underline decoration-dotted underline-offset-4 opacity-60',
            ]"
            :style="{ left: at + 'px', minWidth: Math.max(2, px(w.end) - at) + 'px' }"
          >{{ w.text }}</span>
        </template>
        <span v-if="line.note" class="absolute left-2.5 top-1 text-[12px] leading-[22px] text-content-tertiary">{{ line.note }}</span>
      </div>
      <i class="absolute bottom-0 top-6 w-0.5 -translate-x-1/2 bg-selection" :style="{ left: mid + 'px' }" />
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { formatClock, frameFloor } from './timeline'
import { textWidth } from './useWords'
import type { PlacedWord, Stop, StopKind } from './words'

const props = defineProps<{
  t: number
  fps: number
  stop: Stop | null
  label: string
  /** The edge on the screen, and the top of the strip. */
  x: number
  y: number
  lines: Array<{ id: string; words: PlacedWord[]; note?: string; loud: (t: number) => number }>
}>()
/** Pixels a second: a short word has room to be read. */
const SCALE = 190
const width = computed(() => Math.min(440, window.innerWidth - 16))
const left = computed(() => Math.max(8, Math.min(window.innerWidth - width.value - 8, props.x - width.value / 2)))
/** Right over the edge, near a side of the screen too. */
const mid = computed(() => Math.max(24, Math.min(width.value - 24, props.x - left.value)))
const px = (t: number) => mid.value + (t - props.t) * SCALE
/** A word is drawn from the frame it starts in, where an edge on it lands. */
const from = (w: PlacedWord) => px(frameFloor(w.at, props.fps))
const on = (w: PlacedWord, kind: StopKind) => props.stop?.kind === kind && props.stop.word?.key === w.key
/** Each word from its own mark on, or right behind the one before it when that one is too long; the caught one always at its mark, over the others. */
function written(words: PlacedWord[]) {
  let end = -Infinity
  return words.map(w => {
    const at = props.stop?.word?.key === w.key ? from(w) : Math.max(from(w), end)
    end = at + textWidth(w.text, 13) + 8
    return { w, left: at }
  })
}
const drawn = computed(() => props.lines.map(l => ({
  ...l,
  written: written(l.words),
  wave: `M0 14${Array.from({ length: Math.ceil(width.value / 3) }, (_, i) => `L${i * 3} ${(14 - 12 * l.loud(props.t + (i * 3 - mid.value) / SCALE)).toFixed(1)}`).join('')}L${width.value} 14Z`,
})))
</script>
