<template>
  <div class="flex min-w-0 select-none" data-testid="production-timeline">
    <!-- Zoom: fit by default; in and out keep the playhead in view. -->
    <div class="flex flex-none flex-col items-center gap-0.5 pr-1 pt-0.5">
      <IconButton title="Zoom in" aria-label="Zoom in" :disabled="zoom >= MAX_ZOOM" @click="setZoom(zoom * 1.6)">
        <MagnifyingGlassPlusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Zoom out" aria-label="Zoom out" :disabled="zoom <= 1" @click="setZoom(zoom / 1.6)">
        <MagnifyingGlassMinusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>

    <div ref="scrollerRef" class="custom-scrollbar min-w-0 flex-1 overflow-x-auto overflow-y-hidden pb-1">
      <div class="relative isolate" :style="{ width: innerWidth + 'px' }">
        <!-- Ruler: click or drag to move the playhead. -->
        <div class="relative h-5 cursor-ew-resize touch-none" data-testid="production-ruler" @pointerdown="onRulerDown">
          <span
            v-for="s in ticks"
            :key="s"
            class="absolute top-0 h-5 border-l border-edge-strong/40 pl-1 font-mono text-[10px] leading-5 tabular-nums text-content-muted"
            :style="{ left: x(s) + 'px' }"
          >{{ tickLabel(s) }}</span>
        </div>

        <div v-if="rows.overlay.length" class="relative mt-1 h-[22px]" data-row="overlay">
          <button
            v-for="it in rows.overlay"
            :key="it.id"
            type="button"
            :class="[blockClass(it), 'bg-selection/20']"
            :style="blockStyle(it)"
            :title="label(it)"
            :data-item="it.id"
            @click="pick(it)"
          >
            <span class="truncate px-1.5 text-[10.5px] leading-[22px] text-content">{{ label(it) }}</span>
            <i v-if="isEdited(it)" class="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent-hi" />
          </button>
        </div>

        <div class="relative mt-1 h-12 coarse:h-14" data-row="main">
          <button
            v-for="(it, i) in rows.main"
            :key="it.id"
            type="button"
            :class="[blockClass(it), ghost.id === it.id ? 'ring-2 ring-inset ring-content' : '']"
            :style="[blockStyle(it), { zIndex: state.selected === it.id ? 100 : i + 1 }, mainBackground(it)]"
            :title="`${label(it)} · ${formatSeconds(shown(it).duration)}`"
            :data-item="it.id"
            @click="pick(it)"
          >
            <span class="absolute bottom-1 left-1 max-w-[calc(100%-8px)] truncate rounded bg-matte/75 px-1 text-[10.5px] leading-4 text-content">{{ label(it) }}</span>
            <i v-if="isEdited(it)" class="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent-hi" />
            <span v-if="ghost.id === it.id" class="absolute left-1 top-1 rounded bg-matte/85 px-1 font-mono text-[10.5px] leading-4 tabular-nums text-content">{{ formatSeconds(ghost.duration) }}</span>
            <!-- Drag an end to trim. Touch uses Length in the panel instead. -->
            <span class="absolute inset-y-0 left-0 w-2 cursor-ew-resize hover:bg-content/40 coarse:hidden" data-edge="start" @pointerdown="onTrimDown($event, it, 'start')" @click.stop />
            <span class="absolute inset-y-0 right-0 w-2 cursor-ew-resize hover:bg-content/40 coarse:hidden" data-edge="end" @pointerdown="onTrimDown($event, it, 'end')" @click.stop />
          </button>
          <!-- The join into each shot after the first: click to pick its transition.
               The selected shot sits on top, so both its ends can be dragged. -->
          <button
            v-for="it in rows.main.slice(1)"
            :key="'join-' + it.id"
            type="button"
            class="absolute -top-1.5 h-3.5 w-3.5 -translate-x-1/2 rounded-full border border-matte transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :class="[
              transitionOf(it).kind === 'cut' ? 'bg-surface-hover hover:bg-surface-active' : 'bg-content-secondary hover:bg-content',
              state.selected === it.id && state.focus === 'transition' ? 'ring-2 ring-selection' : '',
            ]"
            :style="{ left: x(it.start + transitionOf(it).duration / 2) + 'px', zIndex: 200 }"
            :title="`Transition into ${label(it)}`"
            :aria-label="`Transition into ${label(it)}`"
            :data-join="it.id"
            @click.stop="pick(it, 'transition')"
          />
        </div>

        <div v-if="rows.text.length" class="relative mt-1 h-[22px]" data-row="text">
          <button
            v-for="it in rows.text"
            :key="it.id"
            type="button"
            :class="[blockClass(it), 'bg-overlay-medium']"
            :style="blockStyle(it)"
            :title="label(it)"
            :data-item="it.id"
            @click="pick(it)"
          >
            <span class="truncate px-1.5 text-[10.5px] leading-[22px] text-content">{{ label(it) }}</span>
            <i v-if="isEdited(it)" class="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent-hi" />
          </button>
        </div>

        <div v-if="rows.audio.length" class="relative mt-1 h-7" data-row="audio">
          <button
            v-for="it in rows.audio"
            :key="it.id"
            type="button"
            :class="[blockClass(it), 'bg-accent/15']"
            :style="blockStyle(it)"
            :title="label(it)"
            :data-item="it.id"
            @click="pick(it)"
          >
            <span class="flex items-center gap-1 truncate px-1.5 text-[10.5px] leading-7 text-content">
              <MusicalNoteIcon class="h-icon-inline w-icon-inline flex-none text-content-secondary" />
              <span class="truncate">{{ label(it) }}</span>
            </span>
            <i v-if="isEdited(it)" class="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent-hi" />
          </button>
        </div>

        <div class="pointer-events-none absolute inset-y-0 w-px bg-content" :style="{ left: x(state.t) + 'px', zIndex: 300 }" data-testid="production-playhead">
          <i class="absolute -left-[3px] top-0 h-[7px] w-[7px] rounded-full bg-content" />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { MagnifyingGlassMinusIcon, MagnifyingGlassPlusIcon, MusicalNoteIcon } from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import { useMediaApi } from '../composables/useMediaApi'
import type { TimelineItem } from './types'
import { formatSeconds, formatShort, isEdited, itemLabel, rowsOf, rulerStep, transitionOf, trimEdit, trimGhost, type Side } from './timeline'
import { setOverride } from './edits'
import { useEditor } from './useProductionEditor'

const PAD = 8
const MAX_ZOOM = 40
const editor = useEditor()
const state = editor.state
const { getThumbnailUrl } = useMediaApi()

const scrollerRef = ref<HTMLElement | null>(null)
const viewWidth = ref(300)
const zoom = ref(1)
const rows = computed(() => rowsOf(state.timeline))
const duration = computed(() => Math.max(0.1, state.timeline?.duration || 0.1))
// Zoom 1 fits the whole video in view.
const pps = computed(() => (Math.max(40, viewWidth.value - PAD * 2) / duration.value) * zoom.value)
const innerWidth = computed(() => Math.ceil(duration.value * pps.value + PAD * 2))
const x = (t: number) => PAD + t * pps.value

let observer: ResizeObserver | null = null
onMounted(() => {
  const el = scrollerRef.value
  if (!el) return
  viewWidth.value = el.clientWidth
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(() => { viewWidth.value = el.clientWidth })
    observer.observe(el)
  }
})
onBeforeUnmount(() => {
  observer?.disconnect()
  endTrim()
})

const ticks = computed(() => {
  const step = rulerStep(pps.value)
  const out: number[] = []
  for (let s = 0; s <= duration.value + 1e-6; s = Math.round((s + step) * 1000) / 1000) out.push(s)
  return out
})
const tickLabel = (s: number) => (Number.isInteger(s) ? formatShort(s) : `${s.toFixed(1)}`)

async function setZoom(next: number) {
  const el = scrollerRef.value
  zoom.value = Math.min(MAX_ZOOM, Math.max(1, next))
  await nextTick()
  // Keep the playhead where it was on screen, or centered when it was off it.
  if (el) el.scrollLeft = Math.max(0, x(state.t) - el.clientWidth / 2)
}

// Keep the playhead in view while playing.
watch(() => state.t, (t) => {
  const el = scrollerRef.value
  if (!state.playing || !el || zoom.value <= 1) return
  const px = x(t)
  if (px > el.scrollLeft + el.clientWidth - 40 || px < el.scrollLeft) el.scrollLeft = Math.max(0, px - 60)
})

// ---- seeking --------------------------------------------------------------------------

function timeAt(clientX: number) {
  const el = scrollerRef.value!
  const r = el.getBoundingClientRect()
  return (clientX - r.left + el.scrollLeft - PAD) / pps.value
}
function onRulerDown(e: PointerEvent) {
  const target = e.currentTarget as HTMLElement
  target.setPointerCapture?.(e.pointerId)
  editor.seek(timeAt(e.clientX))
  const move = (ev: PointerEvent) => editor.seek(timeAt(ev.clientX))
  const up = () => {
    target.removeEventListener('pointermove', move)
    target.removeEventListener('pointerup', up)
    target.removeEventListener('pointercancel', up)
  }
  target.addEventListener('pointermove', move)
  target.addEventListener('pointerup', up)
  target.addEventListener('pointercancel', up)
}

let suppressClick = false
function pick(it: TimelineItem, focus: 'transition' | null = null) {
  if (suppressClick) { suppressClick = false; return }
  editor.select(it.id, focus)
  const tr = transitionOf(it)
  const t = state.t
  const end = it.start + it.duration
  if (focus === 'transition') {
    editor.player.value?.pause()
    editor.seek(Math.min(it.start + tr.duration / 2, end - 0.02))
  } else if (t < it.start + tr.duration || t >= end) {
    editor.player.value?.pause()
    editor.seek(Math.min(it.start + tr.duration + 0.04, end - 0.02))
  }
}

// ---- trimming -------------------------------------------------------------------------

const ghost = reactive({ id: null as string | null, start: 0, duration: 0 })
let trim: { it: TimelineItem; side: Side; x: number; dt: number; el: HTMLElement; pointerId: number } | null = null

function onTrimDown(e: PointerEvent, it: TimelineItem, side: Side) {
  if (e.button !== 0) return
  e.preventDefault()
  e.stopPropagation()
  editor.select(it.id)
  const el = e.currentTarget as HTMLElement
  el.setPointerCapture?.(e.pointerId)
  trim = { it, side, x: e.clientX, dt: 0, el, pointerId: e.pointerId }
  Object.assign(ghost, { id: it.id, start: it.start, duration: it.duration })
  el.addEventListener('pointermove', onTrimMove)
  el.addEventListener('pointerup', onTrimUp)
  el.addEventListener('pointercancel', endTrim)
}
function onTrimMove(e: PointerEvent) {
  if (!trim) return
  trim.dt = (e.clientX - trim.x) / pps.value
  Object.assign(ghost, trimGhost(trim.it, trim.side, trim.dt))
}
function onTrimUp() {
  const t = trim
  endTrim()
  if (!t) return
  suppressClick = true
  setTimeout(() => { suppressClick = false }, 0)
  // Less than a frame is a click, not a trim.
  if (Math.abs(t.dt) < 1 / (state.timeline?.fps || 60)) return
  const { key, value } = trimEdit(t.it, t.side, t.dt)
  editor.edit(e => setOverride(e, t.it.id, key, value))
}
function endTrim() {
  if (trim) {
    trim.el.removeEventListener('pointermove', onTrimMove)
    trim.el.removeEventListener('pointerup', onTrimUp)
    trim.el.removeEventListener('pointercancel', endTrim)
  }
  trim = null
  ghost.id = null
}

// ---- drawing --------------------------------------------------------------------------

const shown = (it: TimelineItem) => (ghost.id === it.id ? ghost : it)
const label = (it: TimelineItem) => itemLabel(it)
function blockStyle(it: TimelineItem) {
  const s = shown(it)
  return { left: `${x(s.start)}px`, width: `${Math.max(3, s.duration * pps.value)}px` }
}
function blockClass(it: TimelineItem) {
  return [
    'absolute inset-y-0 overflow-hidden rounded-media text-left transition-[box-shadow] duration-150',
    'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60',
    state.selected === it.id && state.focus !== 'transition' ? 'ring-2 ring-inset ring-selection' : 'shadow-[inset_0_0_0_1px_rgb(var(--color-matte-rgb))]',
  ]
}
function mainBackground(it: TimelineItem) {
  if (it.kind === 'card') return { background: it.color || '#000' }
  if (it.kind === 'clip' || it.kind === 'still') {
    return {
      backgroundColor: 'rgb(var(--color-surface-raised-rgb))',
      backgroundImage: `url("${getThumbnailUrl(it.media_id, 256)}")`,
      backgroundSize: 'cover',
      backgroundPosition: 'center',
    }
  }
  return {}
}
</script>
