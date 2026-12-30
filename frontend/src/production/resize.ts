// Pulling words and graphics to their size on the picture. Boxes are pulled by
// their corners and sides, arrows by their two ends; what is made of letters
// or has a shape of its own grows as a whole. The numbers here are the hand
// edits that put the thing where it was let go (backend/productions/elements.py placed).
import { centerOf, middleOf, settingsOf } from './effective.ts'
import type { GraphicItem, Rect, TextItem } from './types'

export type Point = [number, number]
export type Way = 'box' | 'whole' | 'ends'

/** What can be pulled about it: its box each way, only the whole of it, or its two ends. */
export function wayOf(it: TextItem | GraphicItem): Way {
  if (it.kind === 'text') return 'whole'
  if (it.element.type === 'arrow') return 'ends'
  return ['shape', 'callout', 'progress'].includes(it.element.type) ? 'box' : 'whole'
}

/** A place to pull at: which way it goes from the middle, -1, 0 or 1 across and down. */
export interface Grip { id: string; x: -1 | 0 | 1; y: -1 | 0 | 1 }
const corner = (id: string, x: -1 | 1, y: -1 | 1): Grip => ({ id, x, y })
const [TL, TR, BL, BR] = [corner('top-left', -1, -1), corner('top-right', 1, -1), corner('bottom-left', -1, 1), corner('bottom-right', 1, 1)]
const [T, R, B, L]: Grip[] = [{ id: 'top', x: 0, y: -1 }, { id: 'right', x: 1, y: 0 }, { id: 'bottom', x: 0, y: 1 }, { id: 'left', x: -1, y: 0 }]

/** The grips of something `w` by `h` on screen, `reach` the room a finger or pointer needs: never so many that there is nowhere left to move it by. */
export function gripsFor(way: Way, w: number, h: number, reach: number): Grip[] {
  if (way === 'ends') return []
  const [flat, slim] = [h < reach * 1.4, w < reach * 1.4]
  if (flat && slim) return [BR]
  if (way === 'whole') return flat || slim ? [TL, BR] : [TL, TR, BL, BR]
  if (flat) return [L, R, B]
  if (slim) return [T, B, R]
  return [TL, TR, BL, BR, ...(w >= reach * 3 ? [T, B] : []), ...(h >= reach * 3 ? [L, R] : [])]
}

/** `rect` pulled by a grip by (dx, dy): what is across from the grip stays. `even` keeps its proportions. */
export function pulled(rect: Rect, grip: Grip, dx: number, dy: number, least: number, even = false): Rect {
  let w = Math.max(least, rect.w + dx * grip.x)
  let h = Math.max(least, rect.h + dy * grip.y)
  if (even) {
    const [kx, ky] = [w / rect.w, h / rect.h]
    // Along the diagonal, whichever way the pointer went further.
    const k = !grip.x ? ky : !grip.y ? kx : Math.abs(kx - 1) > Math.abs(ky - 1) ? kx : ky
    return grown(rect, grip, k)
  }
  if (!grip.x) w = rect.w
  if (!grip.y) h = rect.h
  return { x: grip.x < 0 ? rect.x + rect.w - w : rect.x, y: grip.y < 0 ? rect.y + rect.h - h : rect.y, w, h }
}

/** `k` times as large, from what is across from the grip. */
export function grown(rect: Rect, grip: Grip, k: number): Rect {
  const [w, h] = [rect.w * k, rect.h * k]
  return {
    x: grip.x < 0 ? rect.x + rect.w - w : grip.x ? rect.x : rect.x + (rect.w - w) / 2,
    y: grip.y < 0 ? rect.y + rect.h - h : grip.y ? rect.y : rect.y + (rect.h - h) / 2, w, h,
  }
}

/** How much larger than its box a circle is drawn: it goes round what is in the box (graphics.py draw_element). */
const ROUND: Point = [1.24, 1.32]
const isRound = (it: TextItem | GraphicItem) => it.kind === 'graphic' && it.element.type === 'callout' && it.element.kind === 'circle'
const about = (r: Rect, kx: number, ky: number): Rect => ({ x: r.x - (r.w * (kx - 1)) / 2, y: r.y - (r.h * (ky - 1)) / 2, w: r.w * kx, h: r.h * ky })
/** The box round what is seen of it, for its own; and back. */
export const seenBox = (it: TextItem | GraphicItem, own: Rect): Rect => (isRound(it) ? about(own, ...ROUND) : own)
export const ownBox = (it: TextItem | GraphicItem, seen: Rect): Rect => (isRound(it) ? about(seen, 1 / ROUND[0], 1 / ROUND[1]) : seen)

const r5 = (v: number) => Math.round(v * 1e5) / 1e5
export interface Frame { width: number; height: number }

/** The size in effect; a number above 3 on words is pixels, from before there was a size. */
export const sizeOf = (it: TextItem | GraphicItem) => it.ov?.size ?? (it.kind === 'graphic' || (it.size != null && it.size <= 3) ? it.size || 1 : 1)
/** How small and how large the server lets it get. */
const LIMITS = { text: [0.4, 3], graphic: [0.1, 10] } as const
/** `k` held to what the size may be. */
export function heldGrowth(it: TextItem | GraphicItem, k: number): number {
  const [lo, hi] = LIMITS[it.kind]
  const size = sizeOf(it)
  return Math.min(Math.max(k, Math.min(1, lo / size)), Math.max(1, hi / size))
}

/** Where its middle, the point it is placed by, is now: a lower third's words sit low in its box. */
function middleNow(it: TextItem | GraphicItem, box: Rect, frame: Frame): Point {
  return it.kind === 'graphic' ? [...(it.placed || middleOf(it))] as Point : [(box.x + box.w / 2) / frame.width, (box.y + box.h / 2) / frame.height]
}

/** The place that takes it from `from` to `to`, its box of the same size, with the middle of the box kept in the frame. */
export function movedPlace(it: TextItem | GraphicItem, from: Rect, dx: number, dy: number, frame: Frame): Point {
  const [x, y] = middleNow(it, from, frame)
  const [bx, by] = [(from.x + from.w / 2) / frame.width, (from.y + from.h / 2) / frame.height]
  const held = (v: number, d: number) => Math.min(1, Math.max(0, v + d)) - v
  return [r5(x + held(bx, dx / frame.width)), r5(y + held(by, dy / frame.height))]
}

export interface Change { size?: number; position?: Point; element?: Record<string, unknown> }

/** Something grown as a whole from the box `from` to `to`. */
export function wholeChange(it: TextItem | GraphicItem, from: Rect, to: Rect, frame: Frame): Change {
  const k = to.w / from.w
  const [x, y] = middleNow(it, from, frame)
  // Everything about it goes away from the point that stayed by the same measure.
  return {
    size: Math.round(sizeOf(it) * k * 1e3) / 1e3,
    position: [r5((to.x + (x * frame.width - from.x) * k) / frame.width), r5((to.y + (y * frame.height - from.y) * k) / frame.height)],
  }
}

/** A graphic whose own settings are `made` once it is moved and sized by hand: the settings before that, and its place. */
function settled(it: GraphicItem, made: Record<string, number[]>): Change {
  const to = centerOf({ ...it.element, ...made })
  // Moved by hand before, it still goes back to its own place; else what is set is its own place.
  const middle = it.placed ? middleOf(it) : to
  const el = settingsOf({ ...it, base: { ...it.base, center: middle }, placed: to, element: { ...it.element, ...made } } as GraphicItem)
  const element = Object.fromEntries(Object.keys(made).map(k => [k, el[k]]))
  return it.placed ? { element, position: [r5(to[0]), r5(to[1])] } : { element }
}

export const boxChange = (it: GraphicItem, to: Rect, frame: Frame): Change =>
  settled(it, { box: [to.x / frame.width, to.y / frame.height, to.w / frame.width, to.h / frame.height] })

/** An arrow with its ends at these fractions of the frame. */
export const endsChange = (it: GraphicItem, start: Point, end: Point): Change => settled(it, { start, end })

/** An arrow's line, in output pixels (graphics.py _arrow_points). */
export function arrowPath(start: Point, end: Point, bend: number, { width: W, height: H }: Frame): string {
  const [ax, ay, bx, by] = [start[0] * W, start[1] * H, end[0] * W, end[1] * H]
  return `M${ax} ${ay} Q${(ax + bx) / 2 - (by - ay) * bend * 0.5} ${(ay + by) / 2 + (bx - ax) * bend * 0.5} ${bx} ${by}`
}
