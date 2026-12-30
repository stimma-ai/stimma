// Several things on the picture moved and pulled as one: words, graphics and
// pictures on top. All go by the same amount, or grow by the same factor about
// the same point, so how they are arranged stays. The numbers here are the hand
// edits that put each where it was let go.
import { middleOf } from './effective.ts'
import { growthOf, growthRange, middleNow, movedPlace, posed, seenBox, sizeOf, wayOf, wholeChange, type Change, type Frame, type Grip, type Point } from './resize.ts'
import type { Moved } from './motion.ts'
import type { GraphicItem, Place, Rect, TextItem, VisualItem } from './types'

type Drawn = TextItem | GraphicItem
/** One of them: its box before its keyframes, and where they have it now. */
export interface Member { it: Drawn | VisualItem; box: Rect; pose: Moved; onScreen: boolean }
export type GroupChange = Change & { place?: Place }

export const STILL: Moved = { dx: 0, dy: 0, rotation: 0, scale: 1, opacity: 1 }
const isDrawn = (it: Drawn | VisualItem): it is Drawn => it.kind === 'text' || it.kind === 'graphic'
const middle = (r: Rect): Point => [r.x + r.w / 2, r.y + r.h / 2]
const round = (v: number, n: number) => Math.round(v * n) / n

// ---- where each is, with the changes the video is not back from yet ---------------------------

/** The box round an arrow's line (graphics.py _arrow_points). */
function arrowBox(el: Record<string, any>, frame: Frame): Rect {
  const [ax, ay, bx, by] = [el.start[0] * frame.width, el.start[1] * frame.height, el.end[0] * frame.width, el.end[1] * frame.height]
  const [cx, cy] = [(ax + bx) / 2 - (by - ay) * (el.bend || 0) * 0.5, (ay + by) / 2 + (bx - ax) * (el.bend || 0) * 0.5]
  const span = (a: number, c: number, b: number): Point => {
    const turn = a - 2 * c + b ? (a - c) / (a - 2 * c + b) : 0
    const all = [a, b, ...(turn > 0 && turn < 1 ? [(1 - turn) ** 2 * a + 2 * (1 - turn) * turn * c + turn ** 2 * b] : [])]
    return [Math.min(...all), Math.max(...all)]
  }
  const [[x0, x1], [y0, y1]] = [span(ax, cx, bx), span(ay, cy, by)]
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 }
}

/** The box of words or a graphic by now: `was` as the video has it, `now` with what the hand changed since. */
export function boxNow(was: Drawn, now: Drawn, frame: Frame): Rect | null {
  const box = was.image?.bbox
  if (!box || was === now) return box || null
  if (now.kind === 'graphic' && wayOf(now) === 'ends') return arrowBox(now.element, frame)
  if (now.kind === 'graphic' && now.element.box && now.element.type !== 'lower_third') {
    const [x, y, w, h] = now.element.box
    return { x: x * frame.width, y: y * frame.height, w: w * frame.width, h: h * frame.height }
  }
  const k = sizeOf(now) / sizeOf(was)
  const from = middleNow(was, box, frame)
  const to = now.kind === 'graphic' ? now.placed || middleOf(now) : now.placed || from
  return { x: to[0] * frame.width + (box.x - from[0] * frame.width) * k, y: to[1] * frame.height + (box.y - from[1] * frame.height) * k, w: box.w * k, h: box.h * k }
}

/** Where a picture on top is by now. */
export function layerNow(rect: Rect, place: Place | null | undefined, frame: Frame): Rect {
  if (!place || 'full' in place) return rect
  const [w, h] = [place.w * frame.width, (place.w * frame.width * rect.h) / rect.w]
  return { x: place.x * frame.width - w / 2, y: place.y * frame.height - h / 2, w, h }
}

/** What is behind a template's words, over the whole frame: it stays where it is. */
export function isBackdrop(it: { part?: string; template?: unknown }, box: Rect, frame: Frame): boolean {
  return !!it.template && it.part === 'background' && box.x <= 1 && box.y <= 1 && box.x + box.w >= frame.width - 1 && box.y + box.h >= frame.height - 1
}

/** The upright box round what is seen of one of them. */
function seenOf(m: Member, box = m.box): Rect {
  const r = posed(isDrawn(m.it) ? seenBox(m.it, box) : box, m.pose)
  const a = (m.pose.rotation * Math.PI) / 180
  const [c, s] = [Math.abs(Math.cos(a)), Math.abs(Math.sin(a))]
  const [w, h] = [r.w * c + r.h * s, r.w * s + r.h * c]
  return { x: r.x + (r.w - w) / 2, y: r.y + (r.h - h) / 2, w, h }
}

/** One outline round all that is on screen; null when nothing is. `at` is where they are by now, by id. */
export function outlineOf(members: readonly Member[], at?: ReadonlyMap<string, Rect> | null): Rect | null {
  const all = members.filter(m => m.onScreen).map(m => seenOf(m, at?.get(m.it.id)))
  if (!all.length) return null
  const [x, y] = [Math.min(...all.map(r => r.x)), Math.min(...all.map(r => r.y))]
  return { x, y, w: Math.max(...all.map(r => r.x + r.w)) - x, h: Math.max(...all.map(r => r.y + r.h)) - y }
}

// ---- how far they can go -----------------------------------------------------------------------

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v))

/** (dx, dy) as far as all of them can go: each keeps its middle in the frame, and some of a picture on top stays in it. */
export function heldMove(members: readonly Member[], dx: number, dy: number, frame: Frame): Point {
  const hold = (d: number, at: 'x' | 'y', side: 'w' | 'h', size: number) => members.reduce((v, { it, box }) => {
    const [lo, hi] = isDrawn(it) ? [-box[side] / 2, size - box[side] / 2] : [-box[side] * 0.8, size - box[side] * 0.2]
    // One that is further out already does not hold the others.
    return clamp(v, Math.min(0, lo - box[at]), Math.max(0, hi - box[at]))
  }, d)
  return [hold(dx, 'x', 'w', frame.width), hold(dy, 'y', 'h', frame.height)]
}

/** How many times as large an outline gets with a corner pulled by (dx, dy): along the way the pointer went further, or its long side where it is thin. */
export function pulledBy(r: Rect, grip: Grip, dx: number, dy: number): number {
  const [kx, ky] = [1 + (dx * grip.x) / r.w, 1 + (dy * grip.y) / r.h]
  if (r.h < r.w / 6) return kx
  if (r.w < r.h / 6) return ky
  return Math.abs(kx - 1) > Math.abs(ky - 1) ? kx : ky
}

/** `k` as far as all of them can grow about `about`: to the sizes there are, with their middles in the frame. */
export function heldScale(members: readonly Member[], about: Point, k: number, frame: Frame): number {
  let [lo, hi] = [0.02, 50]
  const within = (a: number, b: number) => { lo = Math.max(lo, Math.min(1, a)); hi = Math.min(hi, Math.max(1, b)) }
  for (const { it, box, pose } of members) {
    if (isDrawn(it)) within(...growthRange(it))
    else within((frame.width * 0.03) / box.w, (frame.width * 3) / box.w)
    const c = middle(box)
    ;[[c[0], pose.dx, about[0], frame.width], [c[1], pose.dy, about[1], frame.height]].forEach(([at, moved, from, size]) => {
      const away = at + moved - from
      if (Math.abs(away) < 1e-6) return
      const [a, b] = [Math.min(0, at), Math.max(size, at)].map(edge => (edge + moved - from) / away)
      within(Math.min(a, b), Math.max(a, b))
    })
  }
  return clamp(k, lo, hi)
}

// ---- where each goes ---------------------------------------------------------------------------

export const movedBox = ({ box }: Member, dx: number, dy: number): Rect => ({ ...box, x: box.x + dx, y: box.y + dy })

/** Its box, `k` times as large as seen from `about`: where its keyframes have it now is what goes there. */
export function scaledBox({ box, pose }: Member, about: Point, k: number): Rect {
  const [cx, cy] = middle(box)
  const to = [about[0] + (cx + pose.dx - about[0]) * k - pose.dx, about[1] + (cy + pose.dy - about[1]) * k - pose.dy]
  return { x: to[0] - (box.w * k) / 2, y: to[1] - (box.h * k) / 2, w: box.w * k, h: box.h * k }
}

function placeOf(to: Rect, frame: Frame): Place {
  const [x, y] = middle(to)
  return { x: round(x / frame.width, 1e4), y: round(y / frame.height, 1e4), w: round(to.w / frame.width, 1e4) }
}

/** The parts of a graphic measured against the frame, not its box, with how small and large each may be (elements.py). */
const WIDTH = [0.001, 0.08]
const MEASURES: Record<string, Record<string, number[]>> = {
  stroke: { width: [0, 0.08] }, glow: { size: [0.001, 0.2] }, shadow: { blur: [0, 0.1], x: [-0.2, 0.2], y: [-0.2, 0.2] },
}
/** Its lines, glow and shadow `k` times as large, over what the hand set in them. */
function measuresAt(it: GraphicItem, k: number, hand: Record<string, any>): Record<string, unknown> | null {
  const el = it.element
  const at = (v: number, [lo, hi]: number[]) => round(clamp(v * k, lo, hi), 1e5)
  const out: Record<string, unknown> = {}
  if (el.type === 'arrow' || (el.type === 'callout' && el.kind !== 'spotlight')) out.width = at(el.width, WIDTH)
  for (const [part, sizes] of Object.entries(MEASURES)) {
    if (!el[part]) continue
    const now = Object.entries(sizes).filter(([n]) => typeof el[part][n] === 'number').map(([n, range]) => [n, at(el[part][n], range)])
    out[part] = { ...(typeof hand[part] === 'object' ? hand[part] : {}), ...Object.fromEntries(now) }
  }
  return Object.keys(out).length ? out : null
}

export function movedChange(m: Member, dx: number, dy: number, frame: Frame): GroupChange {
  return isDrawn(m.it) ? { position: movedPlace(m.it, m.box, dx, dy, frame) } : { place: placeOf(movedBox(m, dx, dy), frame) }
}

/** What puts it in the box `to`; `hand` is what the hand set of a graphic by now. */
export function scaledChange(m: Member, to: Rect, frame: Frame, hand: Record<string, unknown> = {}): GroupChange {
  if (!isDrawn(m.it)) return { place: placeOf(to, frame) }
  const change = wholeChange(m.it, m.box, to, frame)
  const element = m.it.kind === 'graphic' ? measuresAt(m.it, growthOf(m.box, to), hand) : null
  return element ? { ...change, element } : change
}

/** A graphic's hand-set settings without what sizing it set: its box, and its lines when it was sized as a whole. */
export function withoutSize(hand: Record<string, any>, sized: boolean): Record<string, unknown> {
  const out = { ...hand }
  delete out.box
  if (!sized) return out
  delete out.width
  for (const [part, sizes] of Object.entries(MEASURES)) {
    // Left empty it stays: the hand may have turned it on.
    if (out[part] && typeof out[part] === 'object') out[part] = Object.fromEntries(Object.entries(out[part]).filter(([n]) => !(n in sizes)))
  }
  return out
}
