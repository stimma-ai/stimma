<template>
  <section class="space-y-1.5" data-testid="production-shape">
    <div class="flex min-h-6 items-center justify-between text-xs font-semibold text-content">
      <span>Shape</span>
      <ResetButton :shown="reshaped" what="Shape" @reset="set(null)" />
    </div>
    <div class="flex gap-1.5" role="group" aria-label="Shape">
      <button
        v-for="s in shapes"
        :key="s.label"
        type="button"
        class="flex min-w-0 flex-1 flex-col items-center justify-end gap-1 rounded-md px-1 py-1.5 text-[11px] leading-4 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:min-h-11"
        :class="s.on ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content'"
        :title="`${s.name}, ${s.size[0]} × ${s.size[1]}`"
        :aria-label="s.name"
        :aria-pressed="s.on"
        :data-shape="s.label"
        @click="set(s.size)"
      >
        <span class="flex h-5 items-center"><i class="block rounded-[2px] border-[1.5px]" :class="s.on ? 'border-selection' : 'border-content-tertiary'" :style="s.glyph" /></span>
        <span class="whitespace-nowrap font-mono tabular-nums">{{ s.label }}</span>
      </button>
    </div>
  </section>
</template>

<script setup lang="ts">
// The shape of the whole video. Another one keeps the short side, so the
// picture stays as sharp; each shot fills it and can be moved inside it.
import { computed } from 'vue'
import ResetButton from './ResetButton.vue'
import { SHAPE, setParam } from './edits'
import { shapeSize } from './timeline'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const doc = computed(() => editor.state.timeline)
const made = computed<[number, number]>(() => doc.value?.shape || [doc.value?.width || 16, doc.value?.height || 9])
const reshaped = computed(() => !!doc.value && (made.value[0] !== doc.value.width || made.value[1] !== doc.value.height))
const SHAPES = [
  { label: '16:9', name: 'Wide', ratio: 16 / 9 },
  { label: '1:1', name: 'Square', ratio: 1 },
  { label: '4:5', name: 'Portrait', ratio: 4 / 5 },
  { label: '9:16', name: 'Tall', ratio: 9 / 16 },
]
const near = (a: number, b: number) => Math.abs(a / b - 1) < 0.08
const shapes = computed(() => {
  const [w, h] = made.value
  const now = (doc.value?.width || 16) / (doc.value?.height || 9)
  return SHAPES.map(s => {
    // Its own shape, or one so close that nobody asked for the difference, is the size it was made at.
    const size: [number, number] = near(w / h, s.ratio) ? [w, h] : shapeSize(w, h, s.ratio)
    const k = 18 / Math.max(s.ratio, 1)
    return { ...s, size, on: near(now, s.ratio), glyph: { width: `${Math.round(k * s.ratio)}px`, height: `${Math.round(k)}px` } }
  })
})
function set(size: [number, number] | null) {
  const own = !size || (size[0] === made.value[0] && size[1] === made.value[1])
  editor.edit(e => setParam(e, SHAPE, own ? undefined : size))
}
</script>
