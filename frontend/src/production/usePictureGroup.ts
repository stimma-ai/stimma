// Several things picked together, on the picture: one outline round what is on
// screen of them, dragged as one and pulled by its corners. What is picked and
// not on screen right now goes along. The numbers are group.ts's.
import { computed, onBeforeUnmount, shallowRef, watch, type Ref } from 'vue'
import { STILL, boxNow, heldMove, heldScale, isBackdrop, layerNow, movedBox, movedChange, outlineOf, pulledBy, scaledBox, scaledChange, type GroupChange, type Member } from './group'
import { gripsFor, type Grip, type Point } from './resize'
import type { Moved } from './motion'
import { allItems, isLayer, isWholeFrame, layerRect, wholeTemplate } from './timeline'
import type { ProductionEditor } from './useProductionEditor'
import type { Edits, GraphicItem, Rect, TextItem, TimelineItem } from './types'

type Drawn = TextItem | GraphicItem
const drawnOf = (it: TimelineItem): it is Drawn => it.kind === 'text' || it.kind === 'graphic'

export function usePictureGroup(o: {
  editor: ProductionEditor
  stage: Ref<HTMLElement | null>
  /** The picture's width on screen. */
  width: () => number
  /** The room a finger or pointer needs. */
  reach: () => number
  onNow: (it: TimelineItem) => boolean
  poseOf: (it: Drawn) => Moved
  isSpot: (it: TimelineItem) => boolean
  /** Put what is set of one item into the draft. */
  withChange: (e: Edits, id: string, change: GroupChange) => Edits
  /** The last drag of each: one still on its way is cleared when another thing is dragged by then. */
  latest: Map<string, unknown>
}) {
  const { editor } = o
  const doc = computed(() => editor.state.timeline)

  /** What is picked together and has a place on the picture; a template's backdrop stays where it is. */
  const members = computed<Member[]>(() => {
    const d = doc.value
    const picked = editor.selectedItems.value
    if (!d || !editor.editing.value || picked.length < 2) return []
    const saved = new Map(allItems(d).map(i => [i.id, i]))
    return picked.flatMap((it): Member[] => {
      const was = saved.get(it.id)
      if (!was) return []
      if (isLayer(it)) {
        const rect = layerRect(it)
        const place = editor.handNow(editor.state.draft, it.id, 'place')
        if (!rect || isWholeFrame(it) || (place && 'full' in place)) return []
        return [{ it, box: JSON.stringify(place) === JSON.stringify(it.ov?.place ?? null) ? rect : layerNow(rect, place, d), pose: STILL, onScreen: o.onNow(it) }]
      }
      if (!drawnOf(it) || !drawnOf(was)) return []
      const box = boxNow(was, it, d)
      if (!box || isBackdrop(it, box, d)) return []
      const onScreen = o.onNow(it)
      return [{ it, box, pose: onScreen ? o.poseOf(it) : STILL, onScreen }]
    })
  })

  /** The drag under way: who takes part as they were when it began, and where each is by now. */
  const drag = shallowRef<{ members: Member[]; at: Map<string, Rect>; grips: Grip[] } | null>(null)
  /** Spotlights that are shown by themselves: their picture is the whole frame's, which cannot be stretched. */
  const spots = shallowRef<Array<{ it: GraphicItem; box: Rect; pose: Moved }>>([])

  const outline = computed(() => (drag.value ? outlineOf(drag.value.members, drag.value.at) : outlineOf(members.value)))
  /** Which are in it, where that is not plain: a template is one thing. */
  const each = computed(() => {
    const now = drag.value || { members: members.value, at: null }
    if (wholeTemplate(doc.value, editor.selectedItems.value)) return []
    return now.members.filter(m => m.onScreen).map(m => outlineOf([m], now.at)!)
  })
  const grips = computed<Array<Grip & { at: Point }>>(() => {
    const [r, d] = [outline.value, doc.value]
    if (!r || !d) return []
    const k = o.width() / d.width
    // The one that is pulled stays, however small the outline gets.
    return (drag.value?.grips || gripsFor('whole', r.w * k, r.h * k, o.reach())).map(g => ({ ...g, at: [r.x + (r.w * (1 + g.x)) / 2, r.y + (r.h * (1 + g.y)) / 2] }))
  })

  const holds = (id: string) => members.value.some(m => m.it.id === id)
  const isInside = ([x, y]: Point) => { const r = outline.value; return !!r && x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h }

  // ---- what is shown while they are dragged, until the video is back with them ------------------

  function show(mine: Member[], at: ReadonlyMap<string, Rect>, token: unknown) {
    const p = editor.player.value
    const saved = new Map(allItems(doc.value).map(i => [i.id, i]))
    const lit: typeof spots.value = []
    for (const { it, pose, onScreen } of mine) {
      const to = at.get(it.id)!
      o.latest.set(it.id, token)
      if (!drawnOf(it)) { p?.setDragBox(it.id, to); continue }
      const from = (saved.get(it.id) as Drawn | undefined)?.image?.bbox
      if (o.isSpot(it)) {
        p?.setDrawnBox(it.id, null)
        if (onScreen) lit.push({ it: it as GraphicItem, box: to, pose })
      } else if (from) p?.setDrawnBox(it.id, { from, to })
    }
    spots.value = lit
  }
  function drop(mine: Member[], token: unknown) {
    const p = editor.player.value
    for (const { it } of mine) {
      // Dragged again by now, it is the later drag's.
      if (o.latest.get(it.id) !== token) continue
      o.latest.delete(it.id)
      if (drawnOf(it)) p?.dropDrawnBox(it.id)
      else p?.setDragBox(it.id, null)
      spots.value = spots.value.filter(s => s.it.id !== it.id)
    }
  }

  /** Every change in one step, and what is on screen kept until the video is back with it. */
  function commit(mine: Member[], token: unknown, changes: Map<string, GroupChange>) {
    const before = editor.state.draft
    const was = doc.value
    editor.edit(e => [...changes].reduce((next, [id, change]) => o.withChange(next, id, change), e))
    if (editor.state.draft === before) return drop(mine, token)
    const stop = watch(() => [doc.value, editor.state.updating], async () => {
      if (doc.value === was && editor.state.updating) return
      stop()
      const lit = mine.filter(m => o.isSpot(m.it))
      drop(mine.filter(m => !lit.includes(m)), token)
      // Shown without its picture, a spotlight stays that way until its new one is there.
      const waiting = () => doc.value !== was && lit.some(m => editor.frames.progress[m.it.id] !== undefined && o.latest.get(m.it.id) === token)
      for (let n = 0; n < 60 && waiting(); n++) await new Promise(done => setTimeout(done, 50))
      drop(lit, token)
    })
  }

  // ---- the drag -------------------------------------------------------------------------------------

  let letGo: (() => void) | null = null
  onBeforeUnmount(() => letGo?.())

  /** Follow the pointer that went down with `e` until it is let go: `plan` says where each is by then, and what puts it there. */
  function follow(e: PointerEvent, el: HTMLElement, plan: (mine: Member[], dx: number, dy: number) => { at: Map<string, Rect>; changes: () => Map<string, GroupChange> }) {
    const d = doc.value
    const view = o.stage.value?.getBoundingClientRect()
    const mine = members.value
    if (!d || !view || !mine.length) return
    letGo?.()
    const scale = d.width / view.width
    const token = {}
    const held = grips.value
    let now: ReturnType<typeof plan> | null = null
    const done = () => {
      letGo = null
      editor.keyDrag.cancel = null
      el.removeEventListener('pointermove', move)
      el.removeEventListener('pointerup', up)
      el.removeEventListener('pointercancel', up)
      document.removeEventListener('lostpointercapture', up)
      stops.forEach(stop => stop())
      drag.value = null
    }
    const cancel = () => { done(); drop(mine, token) }
    const move = (ev: PointerEvent) => {
      if (ev.pointerId !== e.pointerId) return
      const [dx, dy] = [ev.clientX - e.clientX, ev.clientY - e.clientY]
      if (!now && Math.hypot(dx, dy) < 2) return
      now = plan(mine, dx * scale, dy * scale)
      drag.value = { members: mine, at: now.at, grips: held }
      show(mine, now.at, token)
    }
    const up = (ev: PointerEvent) => {
      if (ev.pointerId !== e.pointerId) return
      if (!now) return done()
      if (ev.type !== 'pointerup') return cancel()
      const changes = now.changes()
      done()
      commit(mine, token, changes)
    }
    const stops = [
      // Something else picked, or another moment of the video: it goes back.
      watch(() => `${editor.state.t}|${members.value.map(m => m.it.id).join()}`, cancel, { flush: 'sync' }),
      // The video is back with the drag before this one: it is shown over the pictures there are now.
      watch(doc, () => { if (now) show(mine, now.at, token) }, { flush: 'post' }),
    ]
    letGo = cancel
    editor.keyDrag.cancel = cancel
    el.setPointerCapture?.(e.pointerId)
    el.addEventListener('pointermove', move)
    el.addEventListener('pointerup', up)
    el.addEventListener('pointercancel', up)
    document.addEventListener('lostpointercapture', up)
    return move
  }
  const boxes = (mine: Member[], to: (m: Member) => Rect) => new Map(mine.map(m => [m.it.id, to(m)]))
  const changesOf = (mine: Member[], change: (m: Member) => GroupChange) => new Map(mine.map(m => [m.it.id, change(m)]))

  /** Take hold of all of them where the pointer went down with `e`; `ev` is where it is by now. */
  function grab(e: PointerEvent, el: HTMLElement, ev: PointerEvent) {
    follow(e, el, (mine, x, y) => {
      const d = doc.value!
      const [dx, dy] = heldMove(mine, x, y, d)
      return { at: boxes(mine, m => movedBox(m, dx, dy)), changes: () => changesOf(mine, m => movedChange(m, dx, dy, d)) }
    })?.(ev)
  }

  /** Pull a corner of the outline: all of them grow from the one across from it. */
  function onGrip(e: PointerEvent, grip: Grip) {
    if (e.button !== 0) return
    // Stopped at the very moment it is measured at.
    if (editor.state.playing) { editor.pause(); editor.seek(editor.player.value?.time ?? editor.state.t) }
    const r = outline.value
    if (!r) return
    const about: Point = [grip.x < 0 ? r.x + r.w : r.x, grip.y < 0 ? r.y + r.h : r.y]
    follow(e, e.currentTarget as HTMLElement, (mine, x, y) => {
      const d = doc.value!
      const k = heldScale(mine, about, pulledBy(r, grip, x, y), d)
      const at = boxes(mine, m => scaledBox(m, about, k))
      return { at, changes: () => changesOf(mine, m => scaledChange(m, at.get(m.it.id)!, d, (editor.handNow(editor.state.draft, m.it.id, 'element') || {}) as Record<string, unknown>)) }
    })
  }

  return { members, outline, each, grips, spots, dragging: computed(() => !!drag.value), holds, isInside, grab, onGrip }
}
