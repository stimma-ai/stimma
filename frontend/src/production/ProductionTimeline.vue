<template>
  <div class="flex min-w-0 select-none" data-testid="production-timeline">
    <!-- Zoom: the scale stays put while editing; Fit shows the whole video again. -->
    <div class="flex flex-none flex-col items-center gap-0.5 pr-1 pt-0.5">
      <IconButton title="Zoom in" aria-label="Zoom in" :disabled="pps >= maxPps - 1e-6" @click="zoomBy(1.6)">
        <MagnifyingGlassPlusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Zoom out" aria-label="Zoom out" :disabled="pps <= minPps + 1e-6" @click="zoomBy(1 / 1.6)">
        <MagnifyingGlassMinusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Show the whole video" aria-label="Fit" data-testid="production-fit" @click="fitAll">
        <ArrowsPointingInIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>

    <div
      ref="scrollerRef"
      class="custom-scrollbar min-w-0 flex-1 overflow-x-auto overflow-y-hidden pb-1"
      data-testid="production-strip"
      @scroll="onScroll"
      @wheel="onWheel"
    >
      <div class="relative isolate" :style="{ width: innerWidth + 'px' }">
        <!-- Ruler: click or drag to move the playhead. -->
        <div class="relative h-5 cursor-ew-resize touch-none overflow-hidden" data-testid="production-ruler" @pointerdown="onRulerDown">
          <span
            v-for="tick in ticks"
            :key="tick.s"
            class="absolute top-0 h-5 whitespace-nowrap border-l border-edge-strong/40 pl-1 font-mono text-[10px] leading-5 tabular-nums text-content-muted"
            :style="{ left: x(tick.s) + 'px' }"
          >{{ tick.label }}</span>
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
            :class="[
              blockClass(it),
              drag?.id === it.id ? 'ring-2 ring-inset ring-content' : '',
              drag?.kind === 'move' && drag.id === it.id ? 'cursor-grabbing opacity-80 shadow-lg' : 'cursor-pointer',
            ]"
            :style="[blockStyle(it), { zIndex: drag?.kind === 'move' && drag.id === it.id ? 150 : i + 1 }, mainBackground(it)]"
            :title="`${label(it)} · ${formatSeconds(place(it).duration)}`"
            :data-item="it.id"
            @pointerdown="onBodyDown($event, it)"
            @click="onBodyClick(it)"
          >
            <!-- Frames along the shot, from where its window starts. -->
            <span v-if="tiles(it).length" class="pointer-events-none absolute inset-0 flex overflow-hidden" aria-hidden="true">
              <span v-for="(tile, j) in tiles(it)" :key="j" class="h-full flex-none" :style="tile" />
            </span>
            <!-- The last frame held past the end of the clip. -->
            <span
              v-if="frozen(it) > 0"
              class="pointer-events-none absolute inset-y-0 right-0 bg-[repeating-linear-gradient(135deg,rgb(var(--color-matte-rgb)/0.6)_0_3px,transparent_3px_7px)]"
              :style="{ width: Math.min(frozen(it) * pps, place(it).duration * pps) + 'px' }"
              data-frozen
            />
            <span class="absolute bottom-1 left-1 max-w-[calc(100%-8px)] truncate rounded bg-matte/75 px-1 text-[10.5px] leading-4 text-content">{{ label(it) }}</span>
            <i v-if="isEdited(it)" class="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent-hi" />
          </button>

          <!-- Where a dragged shot will land. -->
          <i
            v-if="drag?.kind === 'move' && drag.order"
            class="pointer-events-none absolute -bottom-0.5 -top-0.5 w-0.5 -translate-x-1/2 rounded-full bg-selection"
            :style="{ left: x(drag.layout.at[drag.id]?.start ?? 0) + 'px', zIndex: 260 }"
            data-testid="production-insert"
          />

          <!-- Two handles at every join: the end of the shot going out, the start of the one coming in. -->
          <span
            v-for="h in handles"
            :key="h.key"
            class="group absolute inset-y-0 flex cursor-ew-resize touch-none coarse:hidden"
            :class="h.side === 'end' ? 'justify-end' : 'justify-start'"
            :style="{ left: h.left + 'px', width: h.width + 'px', zIndex: 210 }"
            :title="h.side === 'end' ? `End of ${h.label}` : `Start of ${h.label}`"
            :data-edge="h.side"
            :data-edge-of="h.id"
            @pointerdown="onTrimDown($event, h.id, h.side)"
            @click.stop
          >
            <i
              class="my-1 w-[3px] rounded-full transition-colors duration-150"
              :class="drag?.kind === 'trim' && drag.id === h.id && drag.side === h.side ? 'bg-content' : 'bg-transparent group-hover:bg-content/70'"
            />
          </span>

          <!-- Transitions: each drawn over its join, as long as it lasts. Cuts are a dot. -->
          <button
            v-for="m in markers"
            :key="'join-' + m.id"
            type="button"
            class="absolute top-0 h-2.5 rounded-full border border-matte transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :class="[
              m.kind === 'cut' ? 'w-2.5 -translate-x-1/2 bg-surface-hover hover:bg-surface-active'
              : m.kind === 'dip' ? 'bg-gradient-to-r from-content/80 via-matte to-content/80 hover:from-content hover:to-content'
              : m.kind === 'wipe' ? 'bg-content/80 hover:bg-content'
              : 'bg-gradient-to-r from-content/30 to-content/90 hover:to-content',
              state.selected === m.id && state.focus === 'transition' ? 'ring-2 ring-selection' : '',
            ]"
            :style="{ left: m.left + 'px', width: m.kind === 'cut' ? undefined : m.width + 'px', zIndex: 220 }"
            :title="m.title"
            :aria-label="m.title"
            :data-join="m.id"
            :data-kind="m.kind"
            @click.stop="pick(byId[m.id], 'transition')"
          />

          <!-- What the drag does, at the edge being dragged. -->
          <span
            v-if="readout"
            class="pointer-events-none absolute top-3 whitespace-nowrap rounded bg-matte/90 px-1.5 font-mono text-[10.5px] leading-4 tabular-nums text-content"
            :style="readout.style"
            data-testid="production-readout"
          >{{ readout.text }}</span>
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
            <svg v-if="wave(it)" class="pointer-events-none absolute inset-0 h-full w-full text-accent/60" :viewBox="`0 0 ${wave(it)!.w} 28`" preserveAspectRatio="none" aria-hidden="true" data-wave>
              <path :d="wave(it)!.d" stroke="currentColor" stroke-width="1.5" fill="none" />
            </svg>
            <span class="relative flex items-center gap-1 truncate px-1.5 text-[10.5px] leading-7 text-content">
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
// The strip: one row per kind of item, at a scale that only zoom and Fit
// change. Dragging a join's handles trims the shot on that side, with the
// rest of the video following live and the picture showing the edge frame;
// dragging a shot's body moves it along the main track.
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { ArrowsPointingInIcon, MagnifyingGlassMinusIcon, MagnifyingGlassPlusIcon, MusicalNoteIcon } from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import { useMediaApi } from '../composables/useMediaApi'
import type { AudioItem, Override, OverrideKey, TimelineItem, VisualItem } from './types'
import {
  dropIndex, formatSeconds, frameFloor, isEdited, itemLabel, moveTo, planTrim, previewLayout, rowsOf, rulerLabel, rulerStep,
  sourceTime, transitionOf, type Layout, type Side, type TrimPlan,
} from './timeline'
import { setOverride } from './edits'
import { framesUrl } from './api'
import { Player } from './player'
import { useEditor } from './useProductionEditor'

const PAD = 8
const HANDLE = 8
const ROW = 48
const SNAP_PX = 6
const editor = useEditor()
const state = editor.state
const session = editor.session
const { getThumbnailUrl } = useMediaApi()

const scrollerRef = ref<HTMLElement | null>(null)
const viewWidth = ref(300)
const rows = computed(() => rowsOf(state.timeline))
const byId = computed<Record<string, TimelineItem>>(() => Object.fromEntries(rows.value.main.map(m => [m.id, m])))
const fps = computed(() => state.timeline?.fps || 24)
const duration = computed(() => Math.max(0.1, state.timeline?.duration || 0.1))

// ---- scale -----------------------------------------------------------------------------

const fitPps = computed(() => Math.max(40, viewWidth.value - PAD * 2) / duration.value)
const minPps = computed(() => fitPps.value * 0.5)
const maxPps = computed(() => fps.value * 24)
/** Pixels per second: set when the editor opens, on zoom and on Fit; never by an edit. */
const pps = computed(() => session.pps ?? fitPps.value)
const shownDuration = computed(() => Math.max(duration.value, drag.value?.layout.duration ?? 0))
const innerWidth = computed(() => Math.max(viewWidth.value, Math.ceil(shownDuration.value * pps.value + PAD * 2)))
const x = (t: number) => PAD + t * pps.value

let observer: ResizeObserver | null = null
let restored = false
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
  endDrag()
})

// The first timeline fixes the scale; a rebuilt strip goes back to where it was.
watch(() => !!state.timeline, async (has) => {
  if (!has || restored) return
  if (session.pps == null) session.pps = fitPps.value
  await nextTick()
  const el = scrollerRef.value
  if (el) el.scrollLeft = session.scrollLeft
  restored = true
}, { immediate: true })

// Until the person zooms, the strip keeps fitting the room it is given (the stage settles its layout after opening).
watch(viewWidth, () => {
  if (session.fitted && restored && !drag.value && state.timeline) session.pps = fitPps.value
})

function onScroll() {
  const el = scrollerRef.value
  if (el && restored) session.scrollLeft = el.scrollLeft
}

async function setPps(next: number, anchor: { t: number; px: number } | null = null) {
  const el = scrollerRef.value
  const value = Math.min(maxPps.value, Math.max(minPps.value, next))
  session.fitted = false
  // Keep a time where it is on screen: the pointer's, or the playhead's when it is in view.
  const px = (t: number) => x(t) - (el?.scrollLeft || 0)
  const keep = anchor || (el && px(state.t) >= 0 && px(state.t) <= el.clientWidth ? { t: state.t, px: px(state.t) } : { t: state.t, px: (el?.clientWidth || 0) / 2 })
  session.pps = value
  await nextTick()
  if (el) el.scrollLeft = Math.max(0, PAD + keep.t * value - keep.px)
}
const zoomBy = (k: number) => setPps(pps.value * k)
async function fitAll() {
  session.pps = fitPps.value
  session.fitted = true
  await nextTick()
  if (scrollerRef.value) scrollerRef.value.scrollLeft = 0
}

function onWheel(e: WheelEvent) {
  const el = scrollerRef.value
  if (!el) return
  if (e.ctrlKey || e.metaKey) {
    e.preventDefault()
    const r = el.getBoundingClientRect()
    const px = e.clientX - r.left
    setPps(pps.value * Math.exp(-e.deltaY * 0.0025), { t: timeAt(e.clientX), px })
    return
  }
  // A plain wheel scrolls the strip sideways, when there is somewhere to go.
  const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY
  const room = el.scrollWidth - el.clientWidth
  if (room <= 0 || !delta) return
  const next = Math.max(0, Math.min(room, el.scrollLeft + delta))
  if (next !== el.scrollLeft) {
    e.preventDefault()
    el.scrollLeft = next
  }
}

const ticks = computed(() => {
  const step = rulerStep(pps.value)
  const out: Array<{ s: number; label: string }> = []
  const width = innerWidth.value
  for (let s = 0; s <= shownDuration.value + 1e-6; s = Math.round((s + step) * 1000) / 1000) {
    const label = rulerLabel(s, step)
    // A label that would run off the end is left out rather than cut.
    if (x(s) + 6 + label.length * 6.2 > width) break
    out.push({ s, label })
  }
  return out
})

// Keep the playhead in view while playing.
watch(() => state.t, (t) => {
  const el = scrollerRef.value
  if (!state.playing || !el || el.scrollWidth <= el.clientWidth) return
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
function pick(it: TimelineItem | undefined, focus: 'transition' | null = null) {
  if (!it) return
  if (suppressClick) { suppressClick = false; return }
  editor.select(it.id, focus)
  const tr = transitionOf(it)
  const t = state.t
  const end = it.start + it.duration
  if (focus === 'transition') {
    editor.player.value?.pause()
    editor.seek(frameFloor(Math.min(it.start + tr.duration / 2, end - 0.02), fps.value))
  } else {
    // Land where the item is fully there: past its transition, or past a text's fade.
    const lead = it.kind === 'text' ? it.fade_in || 0 : tr.duration
    if (t < it.start + lead || t >= end) {
      editor.player.value?.pause()
      editor.seek(frameFloor(Math.min(it.start + lead + 0.5 / fps.value, end - 0.5 / fps.value), fps.value))
    }
  }
}

// ---- dragging: trims and moves --------------------------------------------------------

interface TrimDrag { kind: 'trim'; id: string; side: Side; plan: TrimPlan; layout: Layout }
interface MoveDrag { kind: 'move'; id: string; dt: number; order: string[] | null; index: number; layout: Layout }
const drag = shallowRef<TrimDrag | MoveDrag | null>(null)
let release: (() => void) | null = null

/** Where an item is drawn: where the drag would put it, else where it is. */
function place(it: TimelineItem): { start: number; duration: number } {
  const d = drag.value
  if (d?.kind === 'move' && d.id === it.id) return { start: it.start + d.dt, duration: it.duration }
  return d?.layout.at[it.id] || it
}

function listen(el: HTMLElement, pointerId: number, move: (e: PointerEvent) => void, up: (e: PointerEvent) => void) {
  el.setPointerCapture?.(pointerId)
  const done = (e: PointerEvent) => { cleanup(); up(e) }
  const cancel = () => { cleanup(); endDrag() }
  const cleanup = () => {
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', done)
    el.removeEventListener('pointercancel', cancel)
    release = null
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', done)
  el.addEventListener('pointercancel', cancel)
  release = cleanup
}

function endDrag() {
  release?.()
  drag.value = null
  editor.player.value?.setPreview(null)
}

function swallowClick() {
  suppressClick = true
  setTimeout(() => { suppressClick = false }, 0)
}

function onTrimDown(e: PointerEvent, id: string, side: Side) {
  if (e.button !== 0) return
  const it = byId.value[id]
  const doc = state.timeline
  if (!it || !doc) return
  e.preventDefault()
  e.stopPropagation()
  editor.player.value?.pause()
  editor.select(it.id)
  const el = scrollerRef.value!
  const x0 = e.clientX + el.scrollLeft
  const edge0 = side === 'end' ? it.start + it.duration : it.start
  const update = (clientX: number) => {
    const dx = clientX + el.scrollLeft - x0
    let dt = dx / pps.value
    // Once it moves, the edge snaps to the playhead within a few pixels.
    if (Math.abs(dx) >= 1 && Math.abs(edge0 + dt - state.t) * pps.value < SNAP_PX) dt = state.t - edge0
    const plan = planTrim(it, side, dt, doc.fps)
    drag.value = { kind: 'trim', id, side, plan, layout: previewLayout(doc, { durations: { [id]: plan.duration } }) }
    showEdge(it, side, plan)
  }
  update(e.clientX)
  listen(e.currentTarget as HTMLElement, e.pointerId, ev => update(ev.clientX), () => {
    const d = drag.value
    endDrag()
    swallowClick()
    if (!d || d.kind !== 'trim' || !d.plan.changed) return
    const ov = (it.ov || {}) as Record<string, unknown>
    editor.edit(e2 => {
      let next = e2
      for (const [key, value] of Object.entries(d.plan.edits as Override)) {
        // A hold of nothing where there was none stays unset.
        if (key === 'freeze' && !value && ov.freeze == null && e2.overrides[id]?.freeze == null) continue
        next = setOverride(next, id, key as OverrideKey, value as any)
      }
      return next
    })
    // The playhead lands inside the shot, at the edge that was moved.
    const at = d.layout.at[id]
    const f = 1 / doc.fps
    editor.seek(side === 'end' ? Math.max(at.start, at.start + at.duration - f) : at.start)
  })
}

/** While an edge is dragged, the picture shows the frame at it. */
function showEdge(it: TimelineItem, side: Side, plan: TrimPlan) {
  const p = editor.player.value
  if (!p) return
  if (it.kind === 'clip' && !it.hold) {
    p.setPreview(side === 'end'
      ? { id: it.id, src: Math.max(plan.srcIn, plan.srcOut - 1e-4), until: plan.srcOut }
      : { id: it.id, src: plan.srcIn, until: plan.srcOut })
  } else {
    p.setPreview({ id: it.id, src: it.kind === 'clip' ? it.src_in : 0 })
  }
}

function onBodyDown(e: PointerEvent, it: TimelineItem) {
  if (e.button !== 0 || e.pointerType === 'touch') return
  const doc = state.timeline
  if (!doc || rows.value.main.length < 2) return
  const el = scrollerRef.value!
  const target = e.currentTarget as HTMLElement
  const x0 = e.clientX + el.scrollLeft
  const ids = rows.value.main.map(m => m.id)
  const base = rows.value.main.map(m => ({ id: m.id, start: m.start, duration: m.duration }))
  listen(target, e.pointerId, ev => {
    const dx = ev.clientX + el.scrollLeft - x0
    if (!drag.value && Math.abs(dx) < 4) return
    if (!drag.value) editor.player.value?.pause()
    // Near either end of the strip, it scrolls along.
    const r = el.getBoundingClientRect()
    if (ev.clientX > r.right - 24) el.scrollLeft += 8
    else if (ev.clientX < r.left + 24) el.scrollLeft -= 8
    const dt = (ev.clientX + el.scrollLeft - x0) / pps.value
    const index = dropIndex(base, it.id, it.start + it.duration / 2 + dt)
    const order = moveTo(ids, it.id, index)
    const changed = order.some((id, i) => id !== ids[i])
    drag.value = { kind: 'move', id: it.id, dt, index, order: changed ? order : null, layout: previewLayout(doc, { order }) }
  }, () => {
    const d = drag.value
    endDrag()
    if (!d || d.kind !== 'move') return
    swallowClick()
    editor.select(it.id)
    if (d.order) editor.moveItem(it.id, d.index)
  })
}
function onBodyClick(it: TimelineItem) {
  pick(it)
}

// ---- drawing --------------------------------------------------------------------------

const label = (it: TimelineItem) => itemLabel(it)
function blockStyle(it: TimelineItem) {
  const s = place(it)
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
    const sprite = it.kind === 'clip' && !it.hold && spriteOk(it.media_id)
    return sprite
      ? { backgroundColor: 'rgb(var(--color-surface-raised-rgb))' }
      : {
          backgroundColor: 'rgb(var(--color-surface-raised-rgb))',
          backgroundImage: `url("${getThumbnailUrl(it.media_id, 256)}")`,
          backgroundSize: 'cover',
          backgroundPosition: 'center',
        }
  }
  return {}
}

/** Seconds of held last frame at the end of an item, as drawn now. */
function frozen(it: TimelineItem): number {
  const d = drag.value
  if (d?.kind === 'trim' && d.id === it.id) return d.plan.freeze
  return it.kind === 'clip' ? Number(it.freeze) || 0 : 0
}

// Frames for the strip come from one sprite per take; a take without one shows its thumbnail.
const SPRITE_HEIGHT = 64
const spriteState = reactive<Record<number, 'loading' | 'ok' | 'failed'>>({})
function spriteCount(it: VisualItem) {
  return Math.max(8, Math.min(64, Math.round((it.media_duration || 4) * 4)))
}
function spriteOk(mediaId: number) {
  return spriteState[mediaId] === 'ok'
}
watch(() => rows.value.main, (main) => {
  for (const it of main) {
    if (it.kind !== 'clip' || it.hold || spriteState[it.media_id]) continue
    spriteState[it.media_id] = 'loading'
    const img = new Image()
    img.onload = () => { spriteState[it.media_id] = img.naturalWidth > 0 ? 'ok' : 'failed' }
    img.onerror = () => { spriteState[it.media_id] = 'failed' }
    img.src = framesUrl(it.media_id, spriteCount(it), SPRITE_HEIGHT)
  }
}, { immediate: true })

function tiles(it: TimelineItem): Array<Record<string, string>> {
  if (it.kind !== 'clip' || it.hold || !spriteOk(it.media_id) || !it.media_duration) return []
  const doc = state.timeline!
  const mw = it.media_width || doc.slots?.[it.slot]?.takes?.find(t => t.id === it.take)?.width || doc.width
  const mh = it.media_height || doc.slots?.[it.slot]?.takes?.find(t => t.id === it.take)?.height || doc.height
  const tw = Math.max(16, ROW * (mw / mh))
  const at = place(it)
  const d = drag.value
  // While its edge is dragged, the frames follow the new window.
  const shown: VisualItem = d?.kind === 'trim' && d.id === it.id
    ? { ...it, src_in: d.plan.srcIn, src_out: d.plan.srcOut, start: at.start, duration: at.duration }
    : { ...it, start: at.start, duration: at.duration }
  const width = at.duration * pps.value
  const n = Math.min(200, Math.ceil(width / tw))
  const count = spriteCount(it)
  const url = framesUrl(it.media_id, count, SPRITE_HEIGHT)
  const out: Array<Record<string, string>> = []
  for (let j = 0; j < n; j++) {
    const t = shown.start + ((j + 0.5) * tw) / pps.value
    const s = sourceTime(shown, Math.min(t, shown.start + shown.duration))
    const i = Math.max(0, Math.min(count - 1, Math.floor((s / it.media_duration) * count)))
    out.push({
      width: `${tw}px`,
      backgroundImage: `url("${url}")`,
      backgroundSize: `${tw * count}px ${ROW}px`,
      backgroundPosition: `${-i * tw}px 0`,
      backgroundRepeat: 'no-repeat',
    })
  }
  return out
}

// Waveforms of the sound items, from the sound the player has already decoded.
const peaks = shallowRef<Record<number, Float32Array | null>>({})
watch(() => [editor.player.value, rows.value.audio.map(a => a.media_id).join(',')] as const, ([p]) => {
  if (!p) return
  for (const a of rows.value.audio) {
    if (a.media_id in peaks.value) continue
    peaks.value = { ...peaks.value, [a.media_id]: null }
    void p.peaks(a.media_id).then(v => { peaks.value = { ...peaks.value, [a.media_id]: v } })
  }
}, { immediate: true })

function wave(it: TimelineItem): { w: number; d: string } | null {
  if (it.kind !== 'audio') return null
  const data = peaks.value[(it as AudioItem).media_id]
  if (!data) return null
  // Drawn to the loudest moment of the take, so a quiet one still shows its shape.
  let top = 0
  for (let i = 0; i < data.length; i++) if (data[i] > top) top = data[i]
  if (top <= 0) return null
  const at = place(it)
  const w = Math.max(1, Math.round(at.duration * pps.value))
  const step = 2
  const parts: string[] = []
  for (let px = 0; px < w; px += step) {
    const s = it.src_in + (px / w) * at.duration
    const i = Math.floor(s * Player.PEAKS_PER_SECOND)
    const v = Math.min(1, (data[i] || 0) / top)
    const h = Math.max(0.5, v * 12)
    parts.push(`M${px} ${14 - h}V${14 + h}`)
  }
  return { w, d: parts.join('') }
}

/** The grab areas at each join, kept apart where shots overlap by little or nothing. */
const handles = computed(() => {
  const main = rows.value.main
  const out: Array<{ key: string; id: string; side: Side; left: number; width: number; label: string }> = []
  main.forEach((it, i) => {
    const p = place(it)
    const prev = main[i - 1]
    const next = main[i + 1]
    const start = x(p.start)
    const end = x(p.start + p.duration)
    const narrow = Math.max(2, Math.min(HANDLE, (end - start) / 3))
    // Start: at a join where the two edges are close, it sits just after the join's middle.
    if (prev) {
      const pe = x(place(prev).start + place(prev).duration)
      const c = pe - start < HANDLE * 2 ? (start + pe) / 2 : start
      out.push({ key: `${it.id}:start`, id: it.id, side: 'start', left: c, width: narrow, label: label(it) })
    } else out.push({ key: `${it.id}:start`, id: it.id, side: 'start', left: start, width: narrow, label: label(it) })
    if (next) {
      const ns = x(place(next).start)
      const c = end - ns < HANDLE * 2 ? (ns + end) / 2 : end
      out.push({ key: `${it.id}:end`, id: it.id, side: 'end', left: c - narrow, width: narrow, label: label(it) })
    } else out.push({ key: `${it.id}:end`, id: it.id, side: 'end', left: end - narrow, width: narrow, label: label(it) })
  })
  return out
})

/** Each join's transition, drawn over the time it takes. */
const markers = computed(() => {
  const d = drag.value
  const main = rows.value.main
  return main.slice(1).map(it => {
    const p = place(it)
    const tr = d && d.kind === 'trim' ? (d.layout.main.find(m => m.id === it.id)?.transition || transitionOf(it)) : transitionOf(it)
    const kinds: Record<string, string> = { cut: 'Cut', dissolve: 'Dissolve', wipe: 'Wipe', dip: 'Dip' }
    const title = tr.kind === 'cut' ? `Into ${label(it)}` : `${kinds[tr.kind]} into ${label(it)}, ${formatSeconds(tr.duration)}`
    if (tr.kind === 'cut') return { id: it.id, kind: tr.kind, left: x(p.start), width: 10, title }
    const [a, b] = tr.kind === 'dip' ? [p.start - tr.duration / 2, p.start + tr.duration / 2] : [p.start, p.start + tr.duration]
    const width = Math.max(10, (b - a) * pps.value)
    return { id: it.id, kind: tr.kind, left: x((a + b) / 2) - width / 2, width, title }
  })
})

const readout = computed(() => {
  const d = drag.value
  if (!d || d.kind !== 'trim') return null
  const it = byId.value[d.id]
  if (!it) return null
  const change = d.plan.duration - it.duration
  const sign = change > 0 ? '+' : change < 0 ? '−' : ''
  let text = `${formatSeconds(d.plan.duration)} (${sign}${formatSeconds(Math.abs(change))})`
  if (d.plan.freeze > 0) text += ` · last frame held ${formatSeconds(d.plan.freeze)}`
  if (d.plan.limited) {
    if (change < 0 || (change === 0 && d.side === 'end')) text += ' · shortest'
    else if (d.side === 'start') text += ' · start of the clip'
    else if (d.plan.freeze > 0) text += ' (longest)'
  }
  const at = d.layout.at[d.id]
  const edge = x(d.side === 'end' ? at.start + at.duration : at.start)
  // Beside the edge, on the side where there is room.
  const left = d.side === 'end' && edge - (scrollerRef.value?.scrollLeft || 0) > 200
  return { text, style: left ? { left: `${edge}px`, transform: 'translateX(calc(-100% - 6px))', zIndex: '240' } : { left: `${edge + 6}px`, zIndex: '240' } }
})
</script>
