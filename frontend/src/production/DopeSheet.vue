<template>
  <div
    ref="rootRef"
    class="relative flex flex-none flex-col gap-px overflow-y-auto overflow-x-hidden overscroll-y-contain [scrollbar-width:none]"
    :style="{ maxHeight: maxHeight + 'px' }"
    data-testid="production-dope-sheet"
    @scroll="emit('scrolled', ($event.target as HTMLElement).scrollTop)"
    @wheel="onWheel"
  >
    <div
      v-if="!rows.length"
      class="relative flex-none overflow-hidden rounded-md bg-overlay-subtle"
      :style="{ height: ROW + 'px' }"
      data-testid="production-dope-empty"
      @pointerdown.self="onEmptyDown"
    >
      <span class="pointer-events-none sticky left-0 inline-block whitespace-nowrap px-2 text-[11px] text-content-tertiary" :style="{ lineHeight: ROW + 'px' }">Select words or a graphic to see how they move</span>
    </div>
    <div
      v-for="row in rows"
      :key="row.key"
      class="relative flex-none rounded-md"
      :class="[row.kind === 'item' ? 'bg-overlay-light' : 'bg-overlay-subtle', waits(row) ? 'opacity-50 transition-opacity delay-200' : '']"
      :style="{ height: ROW + 'px' }"
      :data-sheet-row="row.key"
      :aria-busy="waits(row) || undefined"
      @pointerdown="onRowDown($event)"
      @dblclick="onRowDouble($event, row)"
    >
      <!-- The stretch the item is on screen. -->
      <i class="pointer-events-none absolute inset-y-1 rounded-sm bg-content/[0.06]" :style="spanStyle(row.item)" />
      <!-- Between keys of one property: the stretch where it changes. -->
      <i
        v-for="(seg, n) in row.kind === 'prop' ? segments(row) : []"
        :key="'s' + n"
        class="pointer-events-none absolute top-1/2 h-0.5 -translate-y-1/2 rounded-full bg-content/25"
        :style="{ left: seg.left + 'px', width: seg.width + 'px' }"
      />
      <button
        v-for="m in marksOf(row)"
        :key="m.key"
        type="button"
        class="group absolute top-1/2 flex h-5 w-5 -translate-x-1/2 -translate-y-1/2 touch-pan-y items-center justify-center focus-visible:outline-none coarse:h-7 coarse:w-7"
        :class="dragging && m.picked === 'all' ? 'cursor-grabbing' : 'cursor-grab'"
        :style="{ left: m.left + 'px', zIndex: m.picked === 'none' ? 1 : 2 }"
        :title="m.title"
        :aria-label="m.title"
        :aria-pressed="m.picked === 'all'"
        :data-key="m.key"
        :data-at="m.at.toFixed(4)"
        :data-past="m.past || undefined"
        @pointerdown.stop="onKeyDown($event, m, row)"
        @dblclick.stop
        @contextmenu.prevent.stop="openMenu($event, nearest($event.clientX, m, row))"
      >
        <i
          class="block rotate-45 rounded-[1px] border transition-colors duration-150 group-focus-visible:ring-2 group-focus-visible:ring-accent/60"
          :class="[
            row.kind === 'item' ? 'h-2.5 w-2.5' : 'h-2 w-2',
            m.picked === 'all' ? 'border-selection bg-selection' : m.picked === 'some' ? 'border-selection bg-surface' : 'border-content/70 bg-content/80 group-hover:bg-content',
            m.past ? 'border-dashed opacity-50' : '',
          ]"
        />
      </button>
    </div>

    <!-- The box being drawn to pick keys. -->
    <i
      v-if="box"
      class="pointer-events-none absolute rounded-sm border border-selection bg-selection/15"
      :style="{ left: Math.min(box.x0, box.x1) + 'px', width: Math.abs(box.x1 - box.x0) + 'px', top: Math.min(box.y0, box.y1) + 'px', height: Math.abs(box.y1 - box.y0) + 'px', zIndex: 5 }"
      data-testid="production-dope-box"
    />
    <!-- Where the dragged keys are going. -->
    <span
      v-if="dragging && readout"
      class="pointer-events-none absolute top-0 whitespace-nowrap rounded bg-matte px-1.5 font-mono text-[11px] leading-5 tabular-nums text-content"
      :style="{ left: readout.left + 'px', zIndex: 6 }"
      data-testid="production-dope-readout"
    >{{ readout.text }}</span>

    <ActionMenu v-if="menu" :x="menu.x" :y="menu.y" :actions="menu.actions" @close="menu = null" />
  </div>
</template>

<script setup lang="ts">
// The dope sheet: under the tracks, a row for each property of the selected
// words and graphics that has keyframes, and a row for each item with all of
// its keys. Keys are picked by a click, more with Shift or Ctrl, many with a
// box; dragged along time they catch on the playhead, other keys, the beats
// and frames (Alt lets them go anywhere). Each change is one undo step,
// written as hand edits like the Motion panel's.
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import ActionMenu from '../components/ActionMenu.vue'
import type { TimelineItem } from './types'
import { formatClock, itemLabel } from './timeline'
import type { Stop } from './words'
import { useEditor } from './useProductionEditor'
import {
  ADDABLE, EASES, PROP_LABELS, addedKey, easedKeys, joined, keyedProps, keysOf, moments, moveRange, movedKeys, parseRef, reach, refName, snapDt, stackOf,
  type Animated, type KeyChange, type SheetKey,
} from './dopeSheet'

const props = defineProps<{
  /** Where a time is on the strip, in its pixels. */
  x: (t: number) => number
  pps: number
  /** The time under a point on the screen. */
  timeAt: (clientX: number) => number
  /** What a key at a time catches on besides the other keys: the playhead, words, beats. `free` for nothing. */
  catchOn: (t: number, free: boolean) => Stop | null
  snapPx: number
  /** The most room the rows take; past it they scroll. */
  maxHeight: number
  /** How much of the top of the strip the ruler covers. */
  covered: number
}>()
const emit = defineEmits<{ scrolled: [top: number] }>()
const ROW = 22
const editor = useEditor()
const state = editor.state
const fps = computed(() => state.timeline?.fps || 24)

/** The items shown: the selected words and graphics, with the keys the draft gives them. */
const items = computed(() => editor.sheetItems.value)

/** By its words, where it has any: a template's parts are all called the same. */
function rowName(it: TimelineItem): string {
  const words = it.kind === 'text' ? it.text : it.kind === 'graphic' && it.element.type === 'lower_third' ? it.element.name : ''
  return String(words || '').trim().split('\n')[0] || itemLabel(it)
}

interface Row { key: string; kind: 'item' | 'prop'; item: TimelineItem & Animated; prop?: string; label: string }
const rows = computed<Row[]>(() => items.value.flatMap(it => [
  { key: `${it.id}`, kind: 'item' as const, item: it, label: rowName(it) },
  ...keyedProps(it).map(p => ({ key: `${it.id}:${p}`, kind: 'prop' as const, item: it, prop: p, label: PROP_LABELS[p] || p })),
]))
/** The key being dragged, and what it is caught on. */
const edge = shallowRef<{ t: number; stop: Stop | null } | null>(null)
defineExpose({ edge, rows, addMenu, addAtPlayhead, ROW, takesWheel, scrollBy: (dy: number) => { if (rootRef.value) rootRef.value.scrollTop += dy } })

/** Up and down over rows that run past their room scrolls them, not the tracks or the strip. */
function takesWheel(e: WheelEvent) {
  const el = rootRef.value
  return !!el && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && el.scrollHeight > el.clientHeight + 1 && Math.abs(e.deltaY) > Math.abs(e.deltaX)
}
function onWheel(e: WheelEvent) {
  if (takesWheel(e)) e.stopPropagation()
}

/** Its keys are on their way: those shown are not to be taken hold of. */
const waits = (row: Row) => !!row.item.pending?.some(p => !row.prop || p === row.prop)
const picked = computed(() => new Set(editor.pickedKeys.value.map(refName)))
const pickNames = (names: Iterable<string>) => editor.pickKeys([...names].map(n => ({ ref: parseRef(n) })))

// ---- marks ------------------------------------------------------------------------

interface Mark { key: string; at: number; /** Where its key really is, when that is outside the item. */ real: number; left: number; names: string[]; picked: 'all' | 'some' | 'none'; title: string; item: TimelineItem & Animated; past: boolean }

/** How far the picked keys are being dragged, and where the one taken hold of is drawn. */
const dragDt = ref(0)
const dragging = ref(false)
const grabbed = ref({ from: 0, at: 0 })
function shownAt(k: SheetKey) {
  if (!dragging.value || !picked.value.has(k.name) || !dragDt.value) return k.at
  const it = items.value.find(i => i.id === k.id)
  return it ? Math.min(it.start + it.duration, Math.max(it.start, k.real + dragDt.value)) : k.at
}
const beyond = (past: boolean, k: { real: number; at: number }) => (past ? (k.real > k.at ? ' (after the end)' : ' (before the start)') : '')

function pickedOf(names: string[]): Mark['picked'] {
  const n = names.filter(x => picked.value.has(x)).length
  return n === 0 ? 'none' : n === names.length ? 'all' : 'some'
}

function marksOf(row: Row): Mark[] {
  const it = row.item
  if (row.kind === 'prop') {
    return keysOf(it, row.prop).map(k => {
      const at = shownAt(k)
      const title = `${row.label} at ${formatClock(k.past && at === k.at ? k.real : at, true)}: ${shown(k.prop, k.value)}${beyond(k.past, k)}`
      return { key: k.name, at, real: k.real, left: props.x(at), names: [k.name], picked: pickedOf([k.name]), title, item: it, past: k.past }
    })
  }
  return moments(it).map(m => {
    const names = m.keys.map(k => k.name)
    const at = m.keys.every(k => picked.value.has(k.name)) ? shownAt(m.keys[0]) : m.at
    const past = m.keys.some(k => k.past)
    // Of several beyond an edge, the one nearest to it leads: the others follow as far behind as they are.
    const lead = m.keys.reduce((a, b) => (Math.abs(b.real - b.at) < Math.abs(a.real - a.at) ? b : a))
    return { key: `${it.id}@${m.at}`, at, real: lead.real, left: props.x(at), names, picked: pickedOf(names), title: `${m.keys.map(k => PROP_LABELS[k.prop] || k.prop).join(', ')} at ${formatClock(at, true)}${beyond(past, m.keys.find(k => k.past) || lead)}`, item: it, past }
  })
}

function shown(prop: string, v: number | string): string {
  if (typeof v === 'string') return v
  if (prop === 'rotation') return `${Math.round(v)}°`
  if (prop === 'tracking') return `${Math.round(v)}`
  return `${Math.round(v * 100)}%`
}

function segments(row: Row) {
  const ks = keysOf(row.item, row.prop).map(shownAt).sort((a, b) => a - b)
  const out: Array<{ left: number; width: number }> = []
  for (let i = 0; i + 1 < ks.length; i++) out.push({ left: props.x(ks[i]), width: Math.max(0, (ks[i + 1] - ks[i]) * props.pps) })
  return out
}

function spanStyle(it: TimelineItem) {
  return { left: props.x(it.start) + 'px', width: Math.max(2, it.duration * props.pps) + 'px' }
}

// ---- picking and dragging -----------------------------------------------------------

const rootRef = ref<HTMLElement | null>(null)
const HOLD_MS = 500

/** The key's item becomes the one the panel shows; picked with others, it stays among them. */
function show(it: TimelineItem) {
  if (!editor.selectedItems.value.some(i => i.id === it.id)) editor.select(it.id)
  else if (state.selected !== it.id) state.selected = it.id
}

/** Inside the item, so the panel and the picture stay on it. */
function seekInside(it: TimelineItem, t: number) {
  editor.player.value?.pause()
  editor.seek(Math.max(it.start, Math.min(t, it.start + it.duration - 0.5 / fps.value)))
}

/** The moves come here even off the element; a pointer that is already gone can't be held. */
function capture(el: HTMLElement, id: number) {
  try { el.setPointerCapture?.(id) } catch { /* It moves on without. */ }
}

function scroller() {
  return rootRef.value?.closest('[data-testid="production-strip"]') as HTMLElement | null
}

/** The key a press is for: where keys are close, the one whose diamond is nearest in the row, not the one drawn last. */
function nearest(clientX: number, pressed: Mark, row: Row): Mark {
  const x = clientX - (rootRef.value?.getBoundingClientRect().left || 0)
  const off = (m: Mark) => Math.abs(m.left - x)
  // In one place, the one picked is on top.
  return marksOf(row).reduce((a, b) => (off(b) < off(a) - 0.5 || (Math.abs(off(b) - off(a)) <= 0.5 && b.picked === 'all' && a.picked !== 'all') ? b : a), pressed)
}

function onKeyDown(e: PointerEvent, pressed: Mark, row: Row) {
  if (e.button !== 0) return
  if (waits(row)) return e.preventDefault()
  const m = nearest(e.clientX, pressed, row)
  e.preventDefault()
  const el = scroller()
  if (!el) return
  const more = e.shiftKey || e.ctrlKey || e.metaKey
  const had = m.picked === 'all'
  const alone = had && m.names.length === 1 && picked.value.size === 1
  show(m.item)
  const now = new Set(picked.value)
  if (more) {
    if (had) m.names.forEach(n => now.delete(n))
    else m.names.forEach(n => now.add(n))
  } else if (!had) {
    now.clear()
    m.names.forEach(n => now.add(n))
  }
  pickNames(now)
  if (more && had) return

  const refs = editor.pickedKeys.value
  const all = items.value
  const [lo, hi] = moveRange(all, refs)
  const others = all.flatMap(it => keysOf(it)).filter(k => !now.has(k.name)).map(k => k.at)
  const target = e.currentTarget as HTMLElement
  const x0 = e.clientX + el.scrollLeft
  capture(target, e.pointerId)
  // A finger held still on a key opens its menu; one that goes up or down scrolls the rows.
  let held = false
  let swiped = false
  const hold = e.pointerType === 'touch' ? setTimeout(() => {
    held = true
    done(true)
    // Lifting it would click what the menu put under it.
    target.addEventListener('touchend', ev => ev.preventDefault(), { once: true })
    openMenuAt(e.clientX, e.clientY, m)
  }, HOLD_MS) : null
  const move = (ev: PointerEvent) => {
    const dx = ev.clientX + el.scrollLeft - x0
    const slack = ev.pointerType === 'touch' ? 6 : 3
    if (hold && !dragging.value && Math.abs(ev.clientY - e.clientY) >= slack) { swiped = true; clearTimeout(hold) }
    if (!dragging.value && Math.abs(dx) < slack) return
    if (hold) clearTimeout(hold)
    if (held) return
    if (!dragging.value) {
      dragging.value = true
      editor.player.value?.pause()
      editor.keyDrag.cancel = cancel
    }
    // Near either end of the strip, it scrolls along.
    const r = el.getBoundingClientRect()
    if (ev.clientX > r.right - 24) el.scrollLeft += 8
    else if (ev.clientX < r.left + 24) el.scrollLeft -= 8
    const raw = (ev.clientX + el.scrollLeft - x0) / props.pps
    const stop = props.catchOn(m.at + raw, ev.altKey)
    const dt = snapDt(m.at, raw, { stops: stop?.kind === 'playhead' ? [stop.t] : [...(stop ? [stop.t] : []), ...others], pps: props.pps, snapPx: props.snapPx, fps: fps.value, free: ev.altKey })
    dragDt.value = Math.min(hi, Math.max(lo, reach(m, dt)))
    edge.value = { t: m.at + dragDt.value, stop }
    grabbed.value = { from: m.at, at: dragDt.value ? Math.min(m.item.start + m.item.duration, Math.max(m.item.start, m.real + dragDt.value)) : m.at }
  }
  const done = (cancelled = false) => {
    if (hold) clearTimeout(hold)
    editor.keyDrag.cancel = null
    target.removeEventListener('pointermove', move)
    target.removeEventListener('pointerup', up)
    target.removeEventListener('pointercancel', cancel)
    const dt = dragDt.value
    const was = dragging.value
    dragging.value = false
    edge.value = null
    dragDt.value = 0
    if (cancelled || held) return
    if (was) {
      if (Math.abs(dt) > 1e-6) editor.editKeys(movedKeys(all, refs, dt, fps.value))
      return
    }
    // A plain click picks just this one and takes the playhead to it; again, the next one drawn in the same place.
    if (!more && !swiped) {
      const stack = alone ? stackOf(keysOf(m.item, refs[0]?.prop), m.names[0]) : []
      const names = stack.length > 1 ? [stack[(stack.findIndex(k => k.name === m.names[0]) + 1) % stack.length].name] : m.names
      pickNames(names)
      if (names.length === 1) state.pressed = parseRef(names[0])
      seekInside(m.item, m.at)
    }
  }
  const up = () => done()
  const cancel = () => done(true)
  target.addEventListener('pointermove', move)
  target.addEventListener('pointerup', up)
  target.addEventListener('pointercancel', cancel)
}

onBeforeUnmount(() => { editor.keyDrag.cancel = null })

/** Readout of the drag: where the grabbed keys are now. */
const readout = computed(() => {
  if (!dragging.value) return null
  const { from, at } = grabbed.value
  const sign = at > from ? '+' : at < from ? '−' : ''
  return { left: props.x(at) + 12, text: `${formatClock(at, true)} (${sign}${Math.abs(at - from).toFixed(2)} s)` }
})

// A box over empty space picks the keys inside it; a click there lets go of them and moves the playhead.
const box = shallowRef<{ x0: number; y0: number; x1: number; y1: number } | null>(null)

/** The part of the sheet on screen: the strip cuts it off, and its own room above and below. */
function visible() {
  const rows = rootRef.value!.getBoundingClientRect()
  const strip = scroller()?.getBoundingClientRect() || rows
  return { left: Math.max(rows.left, strip.left), right: Math.min(rows.right, strip.right), top: Math.max(rows.top, strip.top + props.covered), bottom: Math.min(rows.bottom, strip.bottom) }
}

function localPoint(e: { clientX: number; clientY: number }) {
  const el = rootRef.value!
  const r = el.getBoundingClientRect()
  return { x: e.clientX - r.left, y: e.clientY - r.top + el.scrollTop }
}

function onEmptyDown(e: PointerEvent) {
  if (e.button !== 0) return
  editor.seek(props.timeAt(e.clientX))
}

function onRowDown(e: PointerEvent) {
  if (e.button !== 0 || !rootRef.value) return
  const target = e.currentTarget as HTMLElement
  const touch = e.pointerType === 'touch'
  const start = localPoint(e)
  const t0 = props.timeAt(e.clientX)
  const keep = e.shiftKey || e.ctrlKey || e.metaKey ? new Set(picked.value) : new Set<string>()
  let moved = false
  // On a touch screen a drag here scrolls the strip; a tap moves the playhead.
  if (!touch) capture(target, e.pointerId)
  const move = (ev: PointerEvent) => {
    // Out of the part on screen, the box stops at its edge.
    const v = visible()
    const clientX = Math.min(v.right, Math.max(v.left, ev.clientX))
    const p = localPoint({ clientX, clientY: Math.min(v.bottom, Math.max(v.top, ev.clientY)) })
    if (!moved && Math.hypot(p.x - start.x, p.y - start.y) < 4) return
    moved = true
    if (touch) return
    box.value = { x0: start.x, y0: start.y, x1: p.x, y1: p.y }
    pickNames(new Set([...keep, ...inBox(t0, props.timeAt(clientX), start.y, p.y)]))
  }
  const finish = (ev: PointerEvent, cancelled: boolean) => {
    target.removeEventListener('pointermove', move)
    target.removeEventListener('pointerup', up)
    target.removeEventListener('pointercancel', cancel)
    box.value = null
    if (cancelled || moved) return
    editor.pickKeys([])
    editor.seek(props.timeAt(ev.clientX))
  }
  const up = (ev: PointerEvent) => finish(ev, false)
  const cancel = (ev: PointerEvent) => finish(ev, true)
  target.addEventListener('pointermove', move)
  target.addEventListener('pointerup', up)
  target.addEventListener('pointercancel', cancel)
}

/** The names of the keys on screen between two times on the rows between two heights. */
function inBox(ta: number, tb: number, ya: number, yb: number): string[] {
  const v = visible()
  const a = Math.max(Math.min(ta, tb), props.timeAt(v.left))
  const b = Math.min(Math.max(ta, tb), props.timeAt(v.right))
  const [top, bottom] = ya <= yb ? [ya, yb] : [yb, ya]
  const root = rootRef.value!.getBoundingClientRect()
  const scrolled = rootRef.value!.scrollTop
  const out: string[] = []
  for (const row of rows.value) {
    const el = rootRef.value!.querySelector(`[data-sheet-row="${CSS.escape(row.key)}"]`) as HTMLElement | null
    if (!el) continue
    const r = el.getBoundingClientRect()
    // A row whose keys are scrolled out of sight is not in the box.
    const middle = (r.top + r.bottom) / 2
    if (middle < v.top || middle > v.bottom) continue
    if (r.bottom - root.top + scrolled < top || r.top - root.top + scrolled > bottom) continue
    for (const k of keysOf(row.item, row.prop)) if (k.at >= a - 1e-6 && k.at <= b + 1e-6) out.push(k.name)
  }
  return out
}

// ---- adding -------------------------------------------------------------------------

/** Keys at a time: one on a property's row, one on each of the item's properties on its own row. */
function addAt(it: TimelineItem & Animated, propsToKey: string[], t: number) {
  const rel = Math.max(0, Math.min(it.duration, t - it.start))
  // The new keys come picked.
  editor.editKeys(propsToKey.reduce((acc, p) => joined(acc, addedKey(it, p, rel, fps.value)), { lists: {}, picks: [] } as KeyChange))
}

function onRowDouble(e: MouseEvent, row: Row) {
  const it = row.item
  // On the frame under the pointer (its first click took the playhead there already).
  const t = Math.round(props.timeAt(e.clientX) * fps.value) / fps.value
  if (t < it.start - 1e-4 || t > it.start + it.duration + 1e-4) return
  seekInside(it, t)
  addAt(it, row.kind === 'prop' ? [row.prop!] : keyedProps(it), t)
}

/** A key on a property at the playhead, at the value it has there now. */
function addAtPlayhead(id: string, prop: string) {
  const it = items.value.find(i => i.id === id)
  if (!it || !inside(it)) return
  addAt(it, [prop], state.t)
}

const inside = (it: TimelineItem) => state.t >= it.start - 1e-4 && state.t <= it.start + it.duration + 1e-4

// ---- menus --------------------------------------------------------------------------

const menu = shallowRef<{ x: number; y: number; actions: any[] } | null>(null)
const CHECK = '<svg viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M16.7 5.3a1 1 0 0 1 0 1.4l-8 8a1 1 0 0 1-1.4 0l-4-4a1 1 0 1 1 1.4-1.4L8 12.6l7.3-7.3a1 1 0 0 1 1.4 0z" clip-rule="evenodd"/></svg>'
const BLANK = '<svg viewBox="0 0 20 20"></svg>'

function openMenu(e: MouseEvent, m: Mark) {
  openMenuAt(e.clientX, e.clientY, m)
}

function openMenuAt(x: number, y: number, m: Mark) {
  show(m.item)
  if (m.picked !== 'all') pickNames(m.names)
  const n = editor.pickedKeys.value.length
  const eases = new Set(items.value.flatMap(it => keysOf(it)).filter(k => picked.value.has(k.name)).map(k => k.ease))
  const one = eases.size === 1 ? [...eases][0] : null
  menu.value = {
    x, y,
    // The keys as they are when it is chosen, not as they were when the menu opened.
    actions: [
      ...EASES.map(x => ({ id: `ease-${x.id}`, label: x.label, icon: one === x.id ? CHECK : BLANK, action: () => editor.editKeys(easedKeys(items.value, editor.pickedKeys.value, x.id)) })),
      { id: 'divider' },
      { id: 'delete-keys', label: n > 1 ? `Delete ${n} keyframes` : 'Delete keyframe', shortcut: 'Del', danger: true, action: () => editor.removeKeys() },
    ],
  }
}

/** What can get a key at the playhead: the item's properties, those with keys first. */
function addMenu(id: string, e: MouseEvent) {
  const it = items.value.find(i => i.id === id)
  if (!it) return
  const has = keyedProps(it)
  const can = [...has, ...ADDABLE.filter(p => !has.includes(p))]
  const off = !inside(it)
  menu.value = {
    x: e.clientX, y: e.clientY,
    actions: can.map(p => ({ id: `add-${p}`, label: PROP_LABELS[p] || p, disabled: off, action: () => addAtPlayhead(id, p) })),
  }
}

</script>
