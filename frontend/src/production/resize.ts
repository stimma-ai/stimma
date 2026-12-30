// Pulling words and graphics to their size on the picture. Boxes are pulled by
// their corners and sides, arrows by their two ends; what is made of letters
// or has a shape of its own grows as a whole. The numbers here are the hand
// edits that put the thing where it was let go (backend/productions/elements.py placed).
import { centerOf, middleOf, settingsOf } from './effective.ts'
import type { Moved } from './motion.ts'
import type { GraphicItem, Rect, TextItem, TextStyle } from './types'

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
/** How many times as small and as large it can still get. */
export function growthRange(it: TextItem | GraphicItem): Point {
  const [lo, hi] = LIMITS[it.kind]
  const size = sizeOf(it)
  return [Math.min(1, lo / size), Math.max(1, hi / size)]
}
/** `k` held to what the size may be. */
export function heldGrowth(it: TextItem | GraphicItem, k: number): number {
  const [lo, hi] = growthRange(it)
  return Math.min(Math.max(k, lo), hi)
}

/** The place it can be let go at: with its middle in the frame, where the server keeps it. */
export function heldInFrame(r: Rect, frame: Frame): Rect {
  const [cx, cy] = [r.x + r.w / 2, r.y + r.h / 2]
  return { ...r, x: r.x + Math.min(frame.width, Math.max(0, cx)) - cx, y: r.y + Math.min(frame.height, Math.max(0, cy)) - cy }
}

// ---- keyframes: what is pulled is the thing as it is moved, turned and scaled now ----------------

/** (x, y) turned by some degrees. */
function turned(x: number, y: number, degrees: number): Point {
  const a = (degrees * Math.PI) / 180
  return [x * Math.cos(a) - y * Math.sin(a), x * Math.sin(a) + y * Math.cos(a)]
}
const middle = (r: Rect): Point => [r.x + r.w / 2, r.y + r.h / 2]
/** A box where its keyframes have it, before it is turned about its middle. */
export function posed(r: Rect, m: Moved): Rect {
  const [cx, cy] = middle(r)
  return { x: cx + m.dx - (r.w * m.scale) / 2, y: cy + m.dy - (r.h * m.scale) / 2, w: r.w * m.scale, h: r.h * m.scale }
}
/** A point of something whose middle is `about`, where the keyframes have it; and back. */
export function posedPoint([x, y]: Point, about: Point, m: Moved): Point {
  const [tx, ty] = turned((x - about[0]) * m.scale, (y - about[1]) * m.scale, m.rotation)
  return [about[0] + m.dx + tx, about[1] + m.dy + ty]
}
export function unposedPoint([x, y]: Point, about: Point, m: Moved): Point {
  const [tx, ty] = turned(x - about[0] - m.dx, y - about[1] - m.dy, -m.rotation)
  return [about[0] + tx / m.scale, about[1] + ty / m.scale]
}
/** `rect` pulled while its keyframes have it moved: (dx, dy) as on screen, and what is across from the grip stays there too. */
export function pulledPosed(rect: Rect, dx: number, dy: number, m: Moved, pull: (dx: number, dy: number) => Rect): Rect {
  const [lx, ly] = turned(dx / m.scale, dy / m.scale, -m.rotation)
  const to = pull(lx, ly)
  const [a, b] = [middle(rect), middle(to)]
  const [cx, cy] = turned((b[0] - a[0]) * m.scale, (b[1] - a[1]) * m.scale, m.rotation)
  return { ...to, x: a[0] + cx - to.w / 2, y: a[1] + cy - to.h / 2 }
}
/** Whether a point is on it, `pad` off its edge at most: a circle and a spotlight are round. */
export function isOn(it: TextItem | GraphicItem, own: Rect, p: Point, m: Moved, pad: number): boolean {
  const r = seenBox(it, own)
  const [cx, cy] = middle(r)
  const [x, y] = unposedPoint(p, [cx, cy], m)
  const [rx, ry] = [r.w / 2 + pad / m.scale, r.h / 2 + pad / m.scale]
  const round = it.kind === 'graphic' && it.element.type === 'callout' && ['circle', 'spotlight'].includes(it.element.kind)
  return round ? ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2 <= 1 : Math.abs(x - cx) <= rx && Math.abs(y - cy) <= ry
}

/** Where its middle, the point it is placed by, is now: a lower third's words sit low in its box. */
export function middleNow(it: TextItem | GraphicItem, box: Rect, frame: Frame): Point {
  return it.kind === 'graphic' ? [...(it.placed || middleOf(it))] as Point : [(box.x + box.w / 2) / frame.width, (box.y + box.h / 2) / frame.height]
}

/** The place that takes it from `from` to `to`, its box of the same size, with the middle of the box kept in the frame. */
export function movedPlace(it: TextItem | GraphicItem, from: Rect, dx: number, dy: number, frame: Frame): Point {
  const [x, y] = middleNow(it, from, frame)
  const [bx, by] = [(from.x + from.w / 2) / frame.width, (from.y + from.h / 2) / frame.height]
  const held = (v: number, d: number) => Math.min(1, Math.max(0, v + d)) - v
  return [r5(x + held(bx, dx / frame.width)), r5(y + held(by, dy / frame.height))]
}

export interface Change { size?: number; position?: Point; element?: Record<string, unknown>; style?: Partial<TextStyle> }

/** How wide its lines may be `k` times as large, so that they break where they did; null for as wide as they may be now. */
function wrapFor(it: TextItem | GraphicItem, from: Rect, k: number, frame: Frame): number | null {
  const wrap = it.look_style?.wrap
  const px = it.font_size
  if (!wrap || !px) return null
  // Words are drawn in whole pixels.
  const real = Math.round(px * k) / px
  const least = ((from.w * Math.max(k, real)) / frame.width) * 1.02
  const size = sizeOf(it)
  const need = it.kind === 'graphic'
    // How many lines its words are on cannot be told: below its own size they are narrowed with it, and widened again on the way back.
    ? Math.max((wrap / Math.min(1, size)) * Math.min(1, size * k), least)
    : from.h > px * 1.9 ? wrap * real * 1.002 : Math.max(wrap, least)
  const next = Math.round(Math.min(3, Math.max(0.05, need)) * 1e4) / 1e4
  return Math.abs(next - wrap) < 1e-4 ? null : next
}

/** How many times as large `to` is, by its longer side: an arrow straight up or across has no width or no height. */
export const growthOf = (from: Rect, to: Rect): number => (from.w >= from.h ? to.w / from.w : to.h / from.h)

/** Something grown as a whole from the box `from` to `to`. */
export function wholeChange(it: TextItem | GraphicItem, from: Rect, to: Rect, frame: Frame): Change {
  const k = growthOf(from, to)
  const [x, y] = middleNow(it, from, frame)
  const wrap = wrapFor(it, from, k, frame)
  // Everything about it goes away from the point that stayed by the same measure.
  return {
    size: Math.round(sizeOf(it) * k * 1e3) / 1e3,
    position: [r5((to.x + (x * frame.width - from.x) * k) / frame.width), r5((to.y + (y * frame.height - from.y) * k) / frame.height)],
    ...(wrap ? { style: { wrap } } : {}),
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

/** An arrow's line between two places in output pixels (graphics.py _arrow_points). */
export const arrowPath = ([ax, ay]: Point, [bx, by]: Point, bend: number): string =>
  `M${ax} ${ay} Q${(ax + bx) / 2 - (by - ay) * bend * 0.5} ${(ay + by) / 2 + (bx - ax) * bend * 0.5} ${bx} ${by}`
