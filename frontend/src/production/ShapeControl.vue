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
    <div v-if="sizes.length > 1" class="flex min-h-8 items-center justify-between gap-2 text-xs text-content-secondary">
      <span>Size</span>
      <span class="flex gap-1.5" role="group" aria-label="Size">
        <button
          v-for="s in sizes"
          :key="s.short"
          type="button"
          class="rounded-md px-2 py-1 font-mono text-[11px] leading-4 tabular-nums transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:min-h-11 coarse:min-w-11"
          :class="s.on ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content'"
          :title="`${s.size[0]} × ${s.size[1]}`"
          :aria-pressed="s.on"
          :data-size="s.short"
          @click="set(s.size)"
        >{{ s.short }}p</button>
      </span>
    </div>
  </section>
</template>

<script setup lang="ts">
// The shape of the whole video. Another one keeps the short side, so the
// picture stays as sharp; each shot fills it and can be moved inside it. A video
// made from small clips can be made larger: its words are then drawn sharp.
import { computed } from 'vue'
import ResetButton from './ResetButton.vue'
import { SHAPE, setParam } from './edits'
import { shapeSize } from './timeline'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const doc = computed(() => editor.state.timeline)
const made = computed<[number, number]>(() => doc.value?.shape || [doc.value?.width || 16, doc.value?.height || 9])
const SHAPES = [
  { label: '16:9', name: 'Wide', ratio: 16 / 9 },
  { label: '1:1', name: 'Square', ratio: 1 },
  { label: '4:5', name: 'Portrait', ratio: 4 / 5 },
  { label: '9:16', name: 'Tall', ratio: 9 / 16 },
]
const near = (a: number, b: number) => Math.abs(a / b - 1) < 0.08
/** What was last asked for, before the video has been laid out again. */
const asked = computed(() => editor.state.draft.params?.[SHAPE] as [number, number] | undefined)
const now = computed<[number, number]>(() => asked.value || [doc.value?.width || 16, doc.value?.height || 9])
const reshaped = computed(() => !!doc.value && (made.value[0] !== now.value[0] || made.value[1] !== now.value[1]))
/** The size it was made at, enlarged so that its short side is `short`. */
function enlarged(short: number): [number, number] {
  const [w, h] = made.value
  return Math.min(w, h) === short ? [w, h] : shapeSize(short, short, w / h)
}
const shapes = computed(() => {
  const [w, h] = made.value
  const short = Math.min(...now.value)
  return SHAPES.map(s => {
    // Its own shape, or one so close that nobody asked for the difference, is the size it was made at.
    const size: [number, number] = near(w / h, s.ratio) ? enlarged(short) : shapeSize(short, short, s.ratio)
    const k = 18 / Math.max(s.ratio, 1)
    return { ...s, size, on: near(now.value[0] / now.value[1], s.ratio), glyph: { width: `${Math.round(k * s.ratio)}px`, height: `${Math.round(k)}px` } }
  })
})
const sizes = computed(() => {
  const short = Math.min(...made.value), current = Math.min(...now.value)
  const all = [short, ...[720, 1080].filter(v => v > short)]
  if (!all.includes(current)) all.push(current)
  const [w, h] = now.value
  const own = near(w / h, made.value[0] / made.value[1])
  return all.sort((a, b) => a - b).map(v => ({ short: v, on: v === current, size: own ? enlarged(v) : shapeSize(v, v, w / h) }))
})
function set(size: [number, number] | null) {
  const own = !size || (size[0] === made.value[0] && size[1] === made.value[1])
  editor.edit(e => setParam(e, SHAPE, own ? undefined : size))
}
</script>
