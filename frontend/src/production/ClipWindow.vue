<template>
  <div class="space-y-1.5" data-testid="production-window">
    <div class="flex min-h-6 items-center justify-between gap-2 text-xs">
      <span class="font-semibold text-content">Part of the {{ item.kind === 'audio' ? 'recording' : 'clip' }}</span>
      <span class="font-mono tabular-nums text-content-tertiary">{{ hoverAt != null && !drag ? formatSeconds(hoverAt) : `${now.from.toFixed(1)}–${now.to.toFixed(1)} of ${formatSeconds(length)}` }}</span>
    </div>
    <div ref="trackRef" class="relative touch-none select-none overflow-hidden rounded-md bg-matte" :style="{ height: H + 'px' }" @pointerdown="onTrack" @pointermove="onHover" @pointerleave="offHover">
      <div v-if="item.kind === 'clip'" class="pointer-events-none absolute inset-0 flex" aria-hidden="true"><i v-for="(tile, i) in tiles" :key="i" class="h-full flex-none" :style="tile" /></div>
      <svg v-if="outline" class="pointer-events-none absolute inset-x-0 bottom-0 w-full" :class="item.kind === 'clip' ? 'bg-black/45 text-white/85' : 'text-accent/70'" :style="{ height: (item.kind === 'clip' ? 16 : H) + 'px' }" viewBox="0 0 400 20" preserveAspectRatio="none" aria-hidden="true"><path :d="outline" fill="currentColor" /></svg>
      <i class="pointer-events-none absolute inset-y-0 left-0 bg-matte/70" :style="{ width: pct(now.from) }" />
      <i class="pointer-events-none absolute inset-y-0 right-0 bg-matte/70" :style="{ width: pct(length - now.to) }" />
      <i v-if="hoverAt != null && !drag" class="pointer-events-none absolute inset-y-0 z-10 w-px bg-content" :style="{ left: pct(hoverAt) }" />
      <!-- Slide it to play another part, for as long. -->
      <div
        class="absolute inset-y-0 rounded-md border-2 border-selection focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
        :class="whole ? '' : drag ? 'cursor-grabbing' : 'cursor-grab'"
        :style="{ left: pct(now.from), width: pct(now.to - now.from) }"
        role="slider"
        tabindex="0"
        :aria-label="`Where in the ${item.kind === 'audio' ? 'recording' : 'clip'} it starts`"
        aria-valuemin="0"
        :aria-valuemax="Math.max(0, length - (now.to - now.from))"
        :aria-valuenow="now.from"
        :aria-valuetext="formatSeconds(now.from)"
        data-testid="production-window-part"
        @pointerdown.stop="start($event, 'move')"
        @keydown.left.down.prevent.stop="nudge(-1, $event)"
        @keydown.right.up.prevent.stop="nudge(1, $event)"
        @keydown.home.prevent.stop="nudge(-Infinity)"
        @keydown.end.prevent.stop="nudge(Infinity)"
      >
        <template v-if="item.kind === 'clip'">
          <span class="absolute inset-y-0 left-0 w-2.5 cursor-ew-resize bg-selection" data-window-edge="start" @pointerdown.stop="start($event, 'start')" />
          <span class="absolute inset-y-0 right-0 w-2.5 cursor-ew-resize bg-selection" data-window-edge="end" @pointerdown.stop="start($event, 'end')" />
        </template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
// The whole clip a shot is taken from, with the part it plays framed: slide
// the frame to play another part of the same length, pull its ends to play
// more or less. The picture follows along.
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import type { AudioItem, OverrideKey, VisualItem } from './types'
import { clamp, formatSeconds, planSlip, planTrim } from './timeline'
import { setOverride } from './edits'
import { fetchPeaks, framesUrl } from './api'
import { useEditor } from './useProductionEditor'

const props = defineProps<{ item: VisualItem | AudioItem }>()
const editor = useEditor()
const H = 48
const trackRef = ref<HTMLElement | null>(null)
const width = ref(280)
let observer: ResizeObserver | null = null
onMounted(() => {
  const el = trackRef.value
  if (!el) return
  width.value = el.clientWidth || width.value
  if (typeof ResizeObserver === 'undefined') return
  observer = new ResizeObserver(() => { if (el.clientWidth) width.value = el.clientWidth })
  observer.observe(el)
})
onBeforeUnmount(() => { observer?.disconnect(); if (drag.value || hoverAt.value != null) editor.player.value?.setPreview(null) })

const length = computed(() => Math.max(0.1, props.item.media_duration || props.item.src_out))
const drag = shallowRef<{ from: number; to: number } | null>(null)
const now = computed(() => drag.value || { from: props.item.src_in, to: Math.min(props.item.src_out, length.value) })
const whole = computed(() => now.value.to - now.value.from > length.value - 0.05)
const pct = (s: number) => `${clamp(s / length.value, 0, 1) * 100}%`

const COUNT = 32
const tiles = computed(() => {
  const it = props.item
  if (it.kind !== 'clip') return []
  const w = Math.max(20, H * ((it.media_width || 16) / (it.media_height || 9)))
  const n = Math.ceil(width.value / w)
  return Array.from({ length: n }, (_, i) => {
    const frame = clamp(Math.floor((((i + 0.5) * w) / width.value) * COUNT), 0, COUNT - 1)
    return { width: `${Math.min(w, width.value - i * w)}px`, backgroundImage: `url("${framesUrl(it.media_id, COUNT, 64)}")`, backgroundSize: `${w * COUNT}px ${H}px`, backgroundPosition: `${-frame * w}px 0` }
  })
})

const peaks = shallowRef<Float32Array | null>(null)
watch(() => props.item.media_id, async id => {
  peaks.value = null
  const it = props.item
  if (it.kind === 'clip' && !it.has_audio) return
  const found = await fetchPeaks(id).catch(() => null)
  if (props.item.media_id === id) peaks.value = found
}, { immediate: true })
const outline = computed(() => {
  const data = peaks.value
  const top = data ? data.reduce((m, v) => Math.max(m, v), 0) : 0
  if (!data || top < 0.02) return ''
  const parts = ['M0 20']
  for (let x = 0; x < 400; x += 2) {
    let v = 0
    for (let i = Math.floor((x / 400) * data.length); i <= Math.floor(((x + 2) / 400) * data.length); i++) v = Math.max(v, data[i] || 0)
    parts.push(`L${x} ${(20 - Math.sqrt(v / top) * 19).toFixed(1)}`)
  }
  return `${parts.join('')}L400 20Z`
})

function commit(edits: Record<string, unknown>, group?: string) {
  const id = props.item.id
  editor.edit(e => Object.entries(edits).reduce((next, [key, value]) =>
    (key === 'freeze' && !value && !(props.item as VisualItem).freeze ? next : setOverride(next, id, key as OverrideKey, value as any)), e), { group, reveal: id })
}

function start(e: PointerEvent, what: 'move' | 'start' | 'end') {
  if (e.button !== 0) return
  const el = e.currentTarget as HTMLElement
  const it = props.item
  const fps = editor.state.timeline?.fps || 24
  const x0 = e.clientX
  editor.player.value?.pause()
  hoverAt.value = null
  el.setPointerCapture?.(e.pointerId)
  let edits: Record<string, unknown> | null = null
  const move = (ev: PointerEvent) => {
    const ds = ((ev.clientX - x0) / width.value) * length.value
    if (what === 'move') {
      const plan = planSlip(it, ds, fps)
      drag.value = { from: plan.srcIn, to: plan.srcOut }
      edits = plan.changed ? plan.edits : null
    } else {
      const plan = planTrim(it, what, ds / ((it as VisualItem).speed || 1), fps)
      drag.value = { from: plan.srcIn, to: plan.srcOut }
      edits = plan.changed ? { ...plan.edits, freeze: 0 } : null
    }
    if (it.kind === 'clip') editor.player.value?.setPreview({ id: it.id, src: what === 'end' ? Math.max(drag.value.from, drag.value.to - 1 / fps) : drag.value.from })
  }
  const done = (ev: PointerEvent) => {
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', done)
    el.removeEventListener('pointercancel', done)
    drag.value = null
    editor.player.value?.setPreview(null)
    if (ev.type !== 'pointerup' || !edits) return
    commit(edits)
    if (it.kind === 'clip') editor.seek(it.start)
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', done)
  el.addEventListener('pointercancel', done)
}
/** Moving along the clip shows its moments, large, before anything is changed. */
const hoverAt = ref<number | null>(null)
function onHover(e: PointerEvent) {
  if (e.buttons || drag.value || editor.state.playing || props.item.kind !== 'clip' || e.pointerType !== 'mouse' || !trackRef.value) return
  hoverAt.value = clamp(((e.clientX - trackRef.value.getBoundingClientRect().left) / width.value) * length.value, 0, length.value - 0.02)
  editor.player.value?.setPreview({ id: props.item.id, src: hoverAt.value })
}
function offHover() {
  if (hoverAt.value == null) return
  hoverAt.value = null
  if (!drag.value) editor.player.value?.setPreview(null)
}
/** A press beside the frame brings it there. */
function onTrack(e: PointerEvent) {
  if (e.button !== 0 || !trackRef.value) return
  const at = ((e.clientX - trackRef.value.getBoundingClientRect().left) / width.value) * length.value
  const plan = planSlip(props.item, at - (now.value.from + now.value.to) / 2, editor.state.timeline?.fps || 24)
  if (plan.changed) commit(plan.edits)
}
function nudge(dir: number, e?: KeyboardEvent) {
  const fps = editor.state.timeline?.fps || 24
  const plan = planSlip(props.item, (dir * (e?.shiftKey ? 10 : 1)) / fps, fps)
  if (plan.changed) commit(plan.edits, `${props.item.id}:slip`)
}
</script>
