<template>
  <div ref="wrapRef" class="relative flex min-h-0 min-w-0 select-none items-center justify-center overflow-hidden bg-matte" @dragstart.prevent>
    <!-- Shift and a press would mark the page's words, and the next drag would be the browser's own of those. -->
    <div class="relative flex-none" :style="{ width: size.w + 'px', height: size.h + 'px' }">
      <div
        ref="stageRef"
        class="h-full w-full touch-none rounded-media"
        :class="grab ? (drag || group.dragging.value ? 'cursor-grabbing' : 'cursor-grab') : ''"
        data-testid="production-viewer"
        @pointerdown="onDown"
        @pointermove="onHover"
      />
      <!-- A spotlight while it is pulled: its picture is the whole frame's, which cannot be stretched. -->
      <div v-for="s in spots" :key="s.id" class="pointer-events-none absolute inset-0 overflow-hidden rounded-media">
        <div class="absolute rounded-[50%]" :style="s.style" />
      </div>
      <!-- Several picked together: one outline round them all, and a faint one round each. -->
      <template v-if="group.outline.value">
        <div v-for="(r, n) in group.each.value" :key="n" class="pointer-events-none absolute outline outline-1 outline-selection/50" :style="percent(r)" data-testid="production-group-each" />
        <div class="pointer-events-none absolute outline outline-1 outline-offset-2 outline-selection" :style="percent(group.outline.value)" data-testid="production-group-outline" />
      </template>
      <!-- The words of the selected text, outlined where they are drawn. -->
      <div
        v-if="textBox"
        class="pointer-events-none absolute outline outline-1 outline-offset-2 outline-selection"
        :style="textBox"
        data-testid="production-text-outline"
      />
      <!-- An arrow, by its line and its two ends. -->
      <svg v-if="arrow" class="pointer-events-none absolute inset-0 h-full w-full overflow-visible" :viewBox="`0 0 ${doc!.width} ${doc!.height}`" fill="none" data-testid="production-arrow-outline">
        <path v-if="arrow.pulled" :d="arrow.path" :stroke="arrow.color" :stroke-width="arrow.width" stroke-linecap="round" />
        <path :d="arrow.path" class="stroke-selection" stroke-width="1" vector-effect="non-scaling-stroke" />
      </svg>
      <span
        v-for="g in grips"
        :key="g.id"
        class="absolute flex h-5 w-5 -translate-x-1/2 -translate-y-1/2 touch-none items-center justify-center coarse:h-11 coarse:w-11"
        :class="g.cursor"
        :style="{ left: `${g.left}%`, top: `${g.top}%` }"
        :title="g.title"
        :data-grip="g.id"
        @pointerdown.stop.prevent="onGrip($event, g)"
      ><i class="border border-white bg-selection shadow-sm" :class="g.shape" /></span>
      <!-- A picture on top: dragged to its place, and by a corner to its size. -->
      <div v-if="layerBox" class="pointer-events-none absolute outline outline-1 outline-selection" :style="layerBox" data-testid="production-layer-outline" />
      <!-- Its corners, in reach where it goes past the frame. -->
      <div v-if="layerSeen" class="pointer-events-none absolute" :style="layerSeen">
        <span
          v-for="c in CORNERS"
          :key="c.id"
          class="pointer-events-auto absolute flex h-5 w-5 touch-none items-center justify-center coarse:h-11 coarse:w-11"
          :class="c.class"
          title="Size"
          :data-corner="c.id"
          @pointerdown.stop.prevent="onCorner($event, c)"
        ><i class="h-2.5 w-2.5 rounded-sm border border-white bg-selection shadow-sm" /></span>
      </div>
    </div>
    <div v-if="editor.state.loading && !editor.state.timeline" class="absolute inset-0 flex items-center justify-center">
      <Spinner size="lg" />
    </div>
  </div>
</template>

<script setup lang="ts">
// The picture at the video's own aspect, as large as the room allows. A click
// plays and pauses; with a shot selected that has room to move, dragging the
// picture moves it. Editing, words on the picture are taken hold of directly: a
// click selects them, another edits them, a drag places them. A template is one
// thing: a click selects all of it, another the part itself. Several selected
// are moved and sized as one (usePictureGroup.ts).
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import Spinner from '../components/ui/Spinner.vue'
import { useMediaApi } from '../composables/useMediaApi'
import { Player } from './player'
import { useEditor } from './useProductionEditor'
import { clamp, isLayer, isWholeFrame, layerRect, rowsOf, thingOf } from './timeline'
import { setOverride } from './edits'
import { useViewport } from '../composables/useViewport'
import { mergeStyle } from './textStyle'
import { movedAt, type Moved } from './motion'
import { usePictureGroup } from './usePictureGroup'
import { isBackdrop, type GroupChange } from './group'
import { arrowPath, boxChange, endsChange, gripsFor, grown, heldGrowth, heldInFrame, isOn, movedPlace, ownBox, posed, posedPoint, pulled, pulledPosed, seenBox, unposedPoint, wayOf, wholeChange, type Change, type Grip, type Point } from './resize'
import type { Edits, GraphicItem, Override, OverrideKey, Rect, TextItem, TimelineItem, VisualItem } from './types'

const editor = useEditor()
const { getMediaFileUrl, getThumbnailUrl } = useMediaApi()
const wrapRef = ref<HTMLElement | null>(null)
const stageRef = ref<HTMLElement | null>(null)
const size = reactive({ w: 0, h: 0 })

const gcd = (a: number, b: number): number => (b ? gcd(b, a % b) : a)

/** The largest picture of exactly the video's shape that fits the room, in whole pixels. */
function fit() {
  const el = wrapRef.value
  if (!el) return
  const doc = editor.state.timeline
  const W = doc && doc.width > 0 ? Math.round(doc.width) : 16
  const H = doc && doc.height > 0 ? Math.round(doc.height) : 9
  const g = gcd(W, H) || 1
  const aw = W / g
  const ah = H / g
  const k = Math.floor(Math.min(el.clientWidth / aw, el.clientHeight / ah))
  if (k >= 1 && aw <= 64 && ah <= 64) {
    size.w = k * aw
    size.h = k * ah
  } else {
    const w = Math.max(0, Math.min(el.clientWidth, (el.clientHeight * W) / H))
    size.w = Math.floor(w)
    size.h = Math.round((size.w * H) / W)
  }
}

let observer: ResizeObserver | null = null
let shown = -1
onMounted(() => {
  const p = new Player(stageRef.value!, {
    file: (id: number) => getMediaFileUrl(id),
    poster: (id: number) => getThumbnailUrl(id, 512, { mode: 'fit' }),
    frames: editor.frames,
  }, {
    onTime: (t) => {
      if (Math.abs(t - shown) > 0.004) { shown = t; editor.state.t = t }
    },
    onState: (playing) => { editor.state.playing = playing },
  })
  p.muted = editor.state.muted
  p.volume = editor.state.volume
  p.loop = editor.state.loop
  p.range = editor.loopRange.value
  editor.player.value = p
  if (editor.state.timeline) {
    p.setTimeline(editor.state.timeline)
    p.seek(editor.state.t)
  }
  if (typeof ResizeObserver !== 'undefined' && wrapRef.value) {
    observer = new ResizeObserver(fit)
    observer.observe(wrapRef.value)
  }
  fit()
})
onBeforeUnmount(() => {
  observer?.disconnect()
  // The editor can outlast the picture; its player must not play on unseen.
  editor.player.value?.destroy()
  editor.player.value = null
  editor.state.playing = false
})
watch(() => [editor.state.timeline?.width, editor.state.timeline?.height], fit)

// ---- direct manipulation --------------------------------------------------------------

// Only while editing; watching, a click plays and pauses.
const selected = computed(() => (editor.editing.value && !group.members.value.length ? editor.selectedItem.value : null))
const doc = computed(() => editor.state.timeline)
const isPicked = (id: string) => editor.state.selected === id || editor.state.picked.includes(id)

/** The selected picture, when it has room to move inside its area. */
const movable = computed(() => {
  const it = selected.value
  if (!it || (it.kind !== 'clip' && it.kind !== 'still') || !doc.value || selectedLayer.value) return null
  const v = it as VisualItem
  const area = v.area || { x: 0, y: 0, w: doc.value.width, h: doc.value.height }
  const box = v.picture || v.box
  if (!box) return null
  const sx = box.w - area.w > 0.5
  const sy = box.h - area.h > 0.5
  return sx || sy ? { item: v, area, box, sx, sy } : null
})

const selectedText = computed(() => {
  const it = selected.value
  return it && (it.kind === 'text' || it.kind === 'graphic') && it.image?.bbox?.w ? it as TextItem : null
})

/** What puts back what is dragged; Escape does, and so does leaving. */
let putBack: (() => void) | null = null
function holdDrag(cancel: (() => void) | null) {
  putBack = cancel
  editor.keyDrag.cancel = cancel
}
onBeforeUnmount(() => putBack?.())

// ---- a picture on top --------------------------------------------------------------------

const CORNERS = [
  { id: 'top-left', x: 0, y: 0, class: 'left-0 top-0 -translate-x-1/2 -translate-y-1/2 cursor-nwse-resize' },
  { id: 'top-right', x: 1, y: 0, class: 'right-0 top-0 translate-x-1/2 -translate-y-1/2 cursor-nesw-resize' },
  { id: 'bottom-left', x: 0, y: 1, class: 'bottom-0 left-0 -translate-x-1/2 translate-y-1/2 cursor-nesw-resize' },
  { id: 'bottom-right', x: 1, y: 1, class: 'bottom-0 right-0 translate-x-1/2 translate-y-1/2 cursor-nwse-resize' },
] as const
/** Where it is while it is dragged, until the new timeline has it there. */
const layerAt = ref<Rect | null>(null)
const onNow = (it: TimelineItem) => editor.state.t >= it.start && editor.state.t < it.start + it.duration
/** Over the whole frame there is nothing to take hold of, unless it is what is selected. */
const covers = (r: Rect) => !!doc.value && r.x <= 1 && r.y <= 1 && r.x + r.w >= doc.value.width - 1 && r.y + r.h >= doc.value.height - 1
const selectedLayer = computed(() => {
  const it = selected.value
  const rect = isLayer(it) ? layerRect(it) : null
  return isLayer(it) && rect && !isWholeFrame(it) ? { item: it, rect } : null
})
const layerBox = computed(() => {
  const d = doc.value
  const s = selectedLayer.value
  if (!s || !d || !onNow(s.item)) return null
  return percent(layerAt.value || s.rect)
})
/** The part of it that is in the frame. */
const layerSeen = computed(() => {
  const d = doc.value
  const r = layerBox.value && (layerAt.value || selectedLayer.value!.rect)
  if (!d || !r) return null
  const x = clamp(r.x, 0, d.width)
  const y = clamp(r.y, 0, d.height)
  return percent({ x, y, w: clamp(r.x + r.w, 0, d.width) - x, h: clamp(r.y + r.h, 0, d.height) - y })
})
function percent(r: Rect) {
  const d = doc.value!
  return { left: `${(r.x / d.width) * 100}%`, top: `${(r.y / d.height) * 100}%`, width: `${(r.w / d.width) * 100}%`, height: `${(r.h / d.height) * 100}%` }
}
/** The picture on top under the pointer: a selected one first, else the topmost. */
function layerUnder(e: PointerEvent): { item: VisualItem; rect: Rect } | null {
  const d = doc.value
  const r = stageRef.value?.getBoundingClientRect()
  if (!editor.editing.value || !d || !r) return null
  const fx = ((e.clientX - r.left) / r.width) * d.width
  const fy = ((e.clientY - r.top) / r.height) * d.height
  const under = rowsOf(d).overlay.flatMap(item => {
    const rect = layerRect(item)
    return rect && onNow(item) && !isWholeFrame(item) && (isPicked(item.id) || !covers(rect)) && fx >= rect.x && fx <= rect.x + rect.w && fy >= rect.y && fy <= rect.y + rect.h ? [{ item, rect }] : []
  })
  return under.find(u => isPicked(u.item.id)) || under[under.length - 1] || null
}
function showLayer(id: string, rect: Rect) {
  layerAt.value = rect
  editor.player.value?.setDragBox(id, rect)
}
function placeLayer(id: string, rect: Rect) {
  const d = doc.value!
  const round = (v: number) => Math.round(v * 1e4) / 1e4
  editor.edit(e => setOverride(e, id, 'place', { x: round((rect.x + rect.w / 2) / d.width), y: round((rect.y + rect.h / 2) / d.height), w: round(rect.w / d.width) }))
  const stop = watch(doc, () => {
    dropLayer(id)
    stop()
  })
}
function dropLayer(id: string) {
  layerAt.value = null
  editor.player.value?.setDragBox(id, null)
}
/** Pull a corner: the one across from it stays. */
function onCorner(e: PointerEvent, corner: typeof CORNERS[number]) {
  const s = selectedLayer.value
  const d = doc.value
  const view = stageRef.value?.getBoundingClientRect()
  if (e.button !== 0 || !s || !d || !view) return
  editor.pause()
  const el = e.currentTarget as HTMLElement
  const scale = d.width / view.width
  const { rect } = s
  let now: Rect | null = null
  el.setPointerCapture?.(e.pointerId)
  const move = (ev: PointerEvent) => {
    const dx = (ev.clientX - e.clientX) * scale * (corner.x ? 1 : -1)
    const dy = (ev.clientY - e.clientY) * scale * (corner.y ? 1 : -1)
    // Along the diagonal, whichever way the pointer went further.
    const w = clamp(rect.w + (Math.abs(dx) > Math.abs(dy) * (rect.w / rect.h) ? dx : dy * (rect.w / rect.h)), d.width * 0.03, d.width * 3)
    const h = w * (rect.h / rect.w)
    now = { x: corner.x ? rect.x : rect.x + rect.w - w, y: corner.y ? rect.y : rect.y + rect.h - h, w, h }
    showLayer(s.item.id, now)
  }
  const stop = () => {
    holdDrag(null)
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', up)
    el.removeEventListener('pointercancel', cancel)
  }
  const cancel = () => {
    stop()
    if (now) dropLayer(s.item.id)
  }
  const up = () => {
    stop()
    if (now) placeLayer(s.item.id, now)
  }
  holdDrag(cancel)
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', up)
  el.addEventListener('pointercancel', cancel)
}

// ---- words and graphics: moved, and pulled to their size ------------------------------------

const { isCoarsePointer } = useViewport()
/** Where its keyframes have it now; while there is nothing to see of it, it is shown at its full size. */
function poseOf(it: TextItem | GraphicItem): Moved {
  const d = doc.value!
  const m = movedAt(it.motion, Math.max(0, editor.state.t - it.start), it.duration, d.width, d.height)
  return m.scale < 0.02 ? { ...m, scale: 1 } : m
}
/** Where what is dragged is by now, until the new timeline has it there: its box before its keyframes, an arrow's ends as they are seen. */
const drawnTo = shallowRef<{ id: string; box?: Rect; ends?: [Point, Point] } | null>(null)
/** The selected words or graphic as they are right now, where they are drawn. */
const drawn = computed(() => {
  const it = selectedText.value
  const d = doc.value
  if (!it || !d || !onNow(it)) return null
  const now = editor.live.value.find(i => i.id === it.id) || it
  const way = wayOf(now)
  const el = now.kind === 'graphic' ? now.element : null
  const held = drawnTo.value?.id === it.id ? drawnTo.value : null
  const b = way === 'box' ? el!.box as number[] : null
  const box = b ? seenBox(now, { x: b[0] * d.width, y: b[1] * d.height, w: b[2] * d.width, h: b[3] * d.height }) : it.image!.bbox!
  const pose = poseOf(it)
  const bbox = it.image!.bbox!
  const about: Point = [bbox.x + bbox.w / 2, bbox.y + bbox.h / 2]
  // An arrow's ends in output pixels, where they are seen; and back to its own, as fractions.
  const ends = way === 'ends' ? [el!.start, el!.end].map(([x, y]: Point) => posedPoint([x * d.width, y * d.height], about, pose)) as [Point, Point] : null
  const own = (p: Point): Point => { const [x, y] = unposedPoint(p, about, pose); return [x / d.width, y / d.height] }
  return { item: now, way, el, box, pose, own, shown: seenBox(it, bbox), at: held?.box || box, ends, endsAt: held?.ends || ends, held: !!held }
})
const textBox = computed(() => (drawn.value && !drawn.value.ends ? { ...percent(posed(drawn.value.at, drawn.value.pose)), transform: turnOf(drawn.value.pose) } : null))
const turnOf = (m: Moved) => (m.rotation ? `rotate(${m.rotation}deg)` : undefined)
const isSpot = (it: TimelineItem) => it.kind === 'graphic' && it.element.type === 'callout' && it.element.kind === 'spotlight'
const spots = computed(() => {
  const s = drawn.value
  const held = group.spots.value.map(g => ({ item: g.it, at: g.box, pose: g.pose, dim: g.it.element.dim }))
  if (s?.held && isSpot(s.item)) held.push({ item: s.item as any, at: s.at, pose: s.pose, dim: s.el!.dim })
  return held.map(h => ({ id: h.item.id, style: { ...percent(posed(h.at, h.pose)), transform: turnOf(h.pose), boxShadow: `0 0 0 200vmax rgb(0 0 0 / ${h.dim})` } }))
})
const arrow = computed(() => {
  const s = drawn.value
  const d = doc.value
  if (!s?.endsAt || !d) return null
  const color = s.el!.color
  return { path: arrowPath(s.endsAt[0], s.endsAt[1], s.el!.bend || 0), pulled: s.held, width: s.el!.width * Math.min(d.width, d.height) * s.pose.scale, color: typeof color === 'string' ? color : 'currentColor' }
})

const SHAPES = { corner: 'h-2.5 w-2.5 rounded-sm', across: 'h-1.5 w-4 rounded-sm', down: 'h-4 w-1.5 rounded-sm', end: 'h-3 w-3 rounded-full' }
const cursorOf = (g: Grip) => (!g.x ? 'cursor-ns-resize' : !g.y ? 'cursor-ew-resize' : g.x === g.y ? 'cursor-nwse-resize' : 'cursor-nesw-resize')
/** A place on the picture, in the frame so that it stays in reach. */
const inFrame = ([x, y]: Point) => ({ left: clamp(x / doc.value!.width, 0, 1) * 100, top: clamp(y / doc.value!.height, 0, 1) * 100 })
const grips = computed(() => {
  const s = drawn.value
  const d = doc.value
  if (group.members.value.length) return group.grips.value.map(g => ({ ...g, ...inFrame(g.at), cursor: cursorOf(g), shape: SHAPES.corner, title: 'Size' }))
  if (!s || !d) return []
  if (s.endsAt) return s.endsAt.map(([x, y], n) => ({ id: n ? 'end' : 'start', x: 0, y: 0, ...inFrame([x, y]), cursor: 'cursor-move', shape: SHAPES.end, title: n ? 'Move the tip' : 'Move the start' }) as Grip & Record<'cursor' | 'shape' | 'title', string> & Record<'left' | 'top', number>)
  const k = (size.w / d.width) * s.pose.scale
  const middle: Point = [s.at.x + s.at.w / 2, s.at.y + s.at.h / 2]
  return gripsFor(s.way, s.box.w * k, s.box.h * k, isCoarsePointer.value ? 44 : 20).map(g => ({
    ...g, ...inFrame(posedPoint([middle[0] + (g.x * s.at.w) / 2, middle[1] + (g.y * s.at.h) / 2], middle, s.pose)),
    cursor: cursorOf(g), shape: g.x && g.y ? SHAPES.corner : g.y ? SHAPES.across : SHAPES.down, title: 'Size',
  }))
})

/** The last drag of each: one still on its way is cleared when another thing is dragged by then. */
const latest = new Map<string, unknown>()
function showDrawn(it: TimelineItem, from: Rect, to: { box?: Rect; ends?: [Point, Point] }) {
  drawnTo.value = { id: it.id, ...to }
  latest.set(it.id, drawnTo.value)
  editor.player.value?.setDrawnBox(it.id, to.ends || isSpot(it) || !to.box ? null : { from, to: to.box })
}
function dropDrawn(id: string) {
  if (drawnTo.value?.id === id) drawnTo.value = null
  latest.delete(id)
  editor.player.value?.dropDrawnBox(id)
}
/** Keep what is on screen until the video is back with it. */
function keepDrawn(id: string, change: () => void) {
  const before = editor.state.draft
  const kept = drawnTo.value
  change()
  // Let go where it was, nothing comes back.
  if (editor.state.draft === before) return dropDrawn(id)
  const was = doc.value
  const spotlit = !!selectedText.value && selectedText.value.id === id && isSpot(selectedText.value)
  // Back with it, or without: nothing is asked for any more.
  const stop = watch(() => [doc.value, editor.state.updating], async () => {
    if (doc.value === was && editor.state.updating) return
    stop()
    if (doc.value !== was && (kept?.ends || spotlit)) {
      // Shown by its outline alone, it stays that way until its new picture is there.
      await nextTick()
      for (let n = 0; n < 60 && editor.frames.progress[id] !== undefined && latest.get(id) === kept; n++) await new Promise(done => setTimeout(done, 50))
    }
    // Pulled again by now, it is the later pull's.
    if (latest.get(id) === kept) dropDrawn(id)
  })
}
const withChange = (e: Edits, id: string, change: GroupChange): Edits => (Object.entries(change) as Array<[OverrideKey, any]>).reduce((next, [key, value]) =>
  setOverride(next, id, key, (key === 'element' ? { ...(editor.handNow(next, id, 'element') || {}), ...value } : key === 'style' ? mergeStyle(editor.handNow(next, id, 'style') || {}, value) : value) as Override[OverrideKey]), e)
const setAll = (id: string, change: Change) => editor.edit(e => withChange(e, id, change), { reveal: id })

/** Several picked together, moved and pulled as one. */
const group = usePictureGroup({ editor, stage: stageRef, width: () => size.w, reach: () => (isCoarsePointer.value ? 44 : 20), onNow, poseOf, isSpot, withChange, latest })

/** Pull the selected words or graphic by a grip: what is across from it stays. */
function onGrip(e: PointerEvent, grip: Grip) {
  if (group.members.value.length) return group.onGrip(e, grip)
  const s = drawn.value
  const d = doc.value
  const view = stageRef.value?.getBoundingClientRect()
  if (e.button !== 0 || !s || !d || !view) return
  editor.pause()
  const el = e.currentTarget as HTMLElement
  const scale = d.width / view.width
  const { item, way, ends } = s
  // Its box as it is on screen now, also where the last pull is still on its way.
  const from = s.at
  let to: Rect | null = null
  let tips: [Point, Point] | null = null
  // Over the picture of it there is by then: the one before may have come back meanwhile.
  const show = (at: { box?: Rect; ends?: [Point, Point] }) => showDrawn(item, drawn.value?.item.id === item.id ? drawn.value.shown : s.shown, at)
  el.setPointerCapture?.(e.pointerId)
  const move = (ev: PointerEvent) => {
    const [dx, dy] = [(ev.clientX - e.clientX) * scale, (ev.clientY - e.clientY) * scale]
    if (!to && !tips && Math.hypot(ev.clientX - e.clientX, ev.clientY - e.clientY) < 2) return
    if (ends) {
      const n = grip.id === 'end' ? 1 : 0
      const at = s.endsAt![n]
      const tip: Point = [clamp(at[0] + dx, 0, d.width), clamp(at[1] + dy, 0, d.height)]
      tips = n ? [s.endsAt![0], tip] : [tip, s.endsAt![1]]
      show({ ends: tips })
      return
    }
    const least = 0.008 * Math.min(d.width, d.height)
    to = pulledPosed(from, dx, dy, s.pose, (x, y) => {
      const r = pulled(from, grip, x, y, least, way === 'whole' || ev.shiftKey)
      return way === 'whole' ? grown(from, grip, heldGrowth(item, r.w / from.w)) : r
    })
    if (way === 'whole') to = heldInFrame(to, d)
    show({ box: to })
  }
  const stop = () => {
    holdDrag(null)
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', up)
    el.removeEventListener('pointercancel', up)
    document.removeEventListener('lostpointercapture', up)
  }
  const cancel = () => {
    stop()
    if (to || tips) dropDrawn(item.id)
  }
  holdDrag(cancel)
  const up = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return
    // Taken away from under the pointer, or from the pointer, it goes back.
    if (ev.type !== 'pointerup' || drawn.value?.item.id !== item.id) return cancel()
    stop()
    if (!to && !tips) return
    keepDrawn(item.id, () => setAll(item.id, item.kind === 'graphic' && tips ? endsChange(item, s.own(tips[0]), s.own(tips[1]))
      : item.kind === 'graphic' && way === 'box' ? boxChange(item, ownBox(item, to!), d) : wholeChange(item, from, to!, d)))
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', up)
  el.addEventListener('pointercancel', up)
  // A grip that is gone by then hears nothing of it: the document does.
  document.addEventListener('lostpointercapture', up)
}

/** The words under the pointer: the selected ones first, else the topmost. What is behind a template's words is under them all. */
function textAt(e: PointerEvent): TextItem | null {
  const d = doc.value
  const r = stageRef.value?.getBoundingClientRect()
  if (!editor.editing.value || !d || !r) return null
  const fx = ((e.clientX - r.left) / r.width) * d.width
  const fy = ((e.clientY - r.top) / r.height) * d.height
  const pad = 6 * (d.width / r.width)
  const t = editor.state.t
  const under = (rowsOf(d).text as TextItem[]).filter((it) => {
    const b = it.image?.bbox
    return !!b && t >= it.start && t < it.start + it.duration && isOn(it, b, [fx, fy], poseOf(it), pad)
  })
  const front = under.filter(it => !isBackdrop(it, it.image!.bbox!, d))
  return front.find(it => it.id === selectedText.value?.id) || front.filter(it => isPicked(it.id)).pop() || front.pop() || under.filter(it => poseOf(it).opacity > 0.01).pop() || null
}
/** Inside the outline of what is picked together, where none of it is: it is taken hold of there too. */
function inGroup(e: PointerEvent) {
  const d = doc.value
  const r = stageRef.value?.getBoundingClientRect()
  return !!d && !!r && !editor.state.playing && group.isInside([((e.clientX - r.left) / r.width) * d.width, ((e.clientY - r.top) / r.height) * d.height])
}

const hoverText = ref(false)
const hoverLayer = ref(false)
const drag = ref(false)
const hoverGroup = ref(false)
const grab = computed(() => hoverText.value || hoverLayer.value || hoverGroup.value || group.dragging.value || (!!movable.value && !selectedText.value && inSelected.value))
const inSelected = computed(() => {
  const it = selected.value
  const t = editor.state.t
  return !!it && t >= it.start && t < it.start + it.duration
})
function onHover(e: PointerEvent) {
  if (drag.value) return
  hoverText.value = !editor.state.playing && !!textAt(e)
  hoverLayer.value = !editor.state.playing && !!layerUnder(e)
  hoverGroup.value = inGroup(e)
}

/** The last press that picked something, to tell a second one right after it. */
let tapped = { at: -1e4, x: 0, y: 0 }
/** The template's part last reached on the picture. One picked on the strip is not: a press on it picks the whole template first. */
let reached = ''
watch(() => `${editor.state.selected}|${editor.state.picked.join()}`, () => { reached = '' }, { flush: 'sync' })
/** Pressed and let go: a thing is picked, all of it when it is a template; again, the part itself; again, its words. */
function tap(e: PointerEvent, it: TimelineItem) {
  const twice = e.timeStamp - tapped.at < 450 && Math.hypot(e.clientX - tapped.x, e.clientY - tapped.y) < 12
  tapped = { at: e.timeStamp, x: e.clientX, y: e.clientY }
  if (e.shiftKey || e.ctrlKey || e.metaKey) return editor.pickThingAlso(it.id)
  const worded = it.kind === 'text' || it.kind === 'graphic'
  const picked = editor.selectedItems.value.map(i => i.id)
  const thing = thingOf(doc.value, it)
  if (picked.length === 1 && picked[0] === it.id && (thing.length < 2 || reached === it.id)) {
    if (worded) editor.state.typing = it.id
    else editor.togglePlayback()
    return
  }
  if (thing.length < 2 || thing.length !== picked.length || !thing.every(id => picked.includes(id))) return editor.pickThing(it.id)
  editor.select(it.id)
  reached = it.id
  if (twice && worded) editor.state.typing = it.id
}

function onDown(e: PointerEvent) {
  if (e.button !== 0) return
  const el = stageRef.value!
  const r = el.getBoundingClientRect()
  const d = doc.value
  const scale = d ? d.width / r.width : 1
  const x0 = e.clientX
  const y0 = e.clientY
  const text = editor.state.playing ? null : textAt(e)
  const layer = editor.state.playing || text ? null : layerUnder(e)
  const thing = text || layer?.item || null
  const together = !thing && inGroup(e)
  const pic = !text && !layer && inSelected.value ? movable.value : null
  let moved = false
  el.setPointerCapture?.(e.pointerId)
  const move = (ev: PointerEvent) => {
    const dx = ev.clientX - x0
    const dy = ev.clientY - y0
    if (!moved && Math.hypot(dx, dy) < 4) return
    if (!moved && !thing && !pic && !together) return
    if (!moved && thing && !isPicked(thing.id)) {
      if (ev.shiftKey || ev.ctrlKey || ev.metaKey) editor.pickThingAlso(thing.id)
      else editor.pickThing(thing.id)
    }
    if (!moved && group.members.value.length) {
      stop()
      group.grab(e, el, ev)
      return
    }
    moved = true
    drag.value = true
    if (text && d) {
      moveDrawn(text, dx * scale, dy * scale)
    } else if (layer) {
      showLayer(layer.item.id, movedLayer(layer.rect, dx * scale, dy * scale))
    } else if (pic) {
      editor.player.value?.setDragBox(pic.item.id, movedBox(pic, dx * scale, dy * scale))
    }
  }
  const stop = () => {
    holdDrag(null)
    drag.value = false
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', up)
    el.removeEventListener('pointercancel', cancel)
  }
  const cancel = () => {
    stop()
    if (!moved) return
    if (text) dropDrawn(text.id)
    else if (layer) dropLayer(layer.item.id)
    else if (pic) editor.player.value?.setDragBox(pic.item.id, null)
  }
  holdDrag(cancel)
  const up = (ev: PointerEvent) => {
    stop()
    if (!moved) {
      if (thing) tap(ev, thing)
      else editor.togglePlayback()
      return
    }
    const dx = (ev.clientX - x0) * scale
    const dy = (ev.clientY - y0) * scale
    if (text && d) {
      const now = editor.live.value.find(i => i.id === text.id) || text
      const position = movedPlace(now, text.image!.bbox!, dx, dy, d)
      keepDrawn(text.id, () => editor.edit(e2 => setOverride(e2, text.id, 'position', position)))
    } else if (layer) {
      placeLayer(layer.item.id, movedLayer(layer.rect, dx, dy))
    } else if (pic) {
      const box = movedBox(pic, dx, dy)
      const frame = { ...(editor.handNow(editor.state.draft, pic.item.id, 'frame') || {}) }
      if (pic.sx) frame.x = slackPosition(box.x, pic.area.x, pic.area.w, box.w)
      if (pic.sy) frame.y = slackPosition(box.y, pic.area.y, pic.area.h, box.h)
      editor.edit(e2 => setOverride(e2, pic.item.id, 'frame', frame))
      const stop = watch(() => selected.value && (selected.value as VisualItem).box, () => {
        editor.player.value?.setDragBox(pic.item.id, null)
        stop()
      })
    }
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', up)
  el.addEventListener('pointercancel', cancel)
}

/** Words or a graphic under the pointer, moved by (dx, dy) output pixels. */
function moveDrawn(it: TextItem, dx: number, dy: number) {
  const s = drawn.value?.item.id === it.id ? drawn.value : null
  const from = seenBox(it, it.image!.bbox!)
  const box = { ...from, x: from.x + dx, y: from.y + dy }
  showDrawn(it, from, s?.ends ? { ends: s.ends.map(([x, y]) => [x + dx, y + dy]) as [Point, Point] } : { box })
}

/** A picture on top moved by (dx, dy), with some of it left in the frame. */
function movedLayer(rect: Rect, dx: number, dy: number): Rect {
  const d = doc.value!
  return { ...rect, x: clamp(rect.x + dx, -rect.w * 0.8, d.width - rect.w * 0.2), y: clamp(rect.y + dy, -rect.h * 0.8, d.height - rect.h * 0.2) }
}

/** The picture's box moved by (dx, dy) output pixels, kept covering its area. */
function movedBox(pic: { area: Rect; box: Rect; sx: boolean; sy: boolean }, dx: number, dy: number): Rect {
  const { area, box } = pic
  const x = pic.sx ? clamp(box.x + dx, area.x + area.w - box.w, area.x) : box.x
  const y = pic.sy ? clamp(box.y + dy, area.y + area.h - box.h, area.y) : box.y
  return { ...box, x, y }
}

/** Where a box sits in its slack: -1 at the area's start edge, 1 at its end edge, 0 centered. */
function slackPosition(pos: number, areaPos: number, areaLen: number, boxLen: number): number {
  const slack = areaLen - boxLen
  if (Math.abs(slack) < 1e-6) return 0
  return Math.round(clamp((2 * (pos - areaPos)) / slack - 1, -1, 1) * 1000) / 1000
}
</script>
