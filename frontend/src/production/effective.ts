// Every part as it is right now: what the program made of it, with every
// change by hand the video is not back from yet laid over it. The panels, the
// dope sheet and the keys all read this one item: a step is counted from it.
import type { AudioItem, CardItem, GraphicItem, Motion, Override, OverrideKey, TextItem, Timeline, VisualItem } from './types'
import { mergeStyle } from './textStyle.ts'
import { presetKeys, presetLength } from './dopeSheet.ts'
import { ownSoundTrims, ownTrims, snapToFrame } from './timeline.ts'

export type Drawn = TextItem | GraphicItem
export type Effective<T extends Drawn = Drawn> = T & {
  /** Another look was just picked: `look_style` is still the old one's, `ov.style` all that is changed on the new one. */
  restyled?: boolean
  /** Properties whose keyframes are on their way: another way in or out was just picked, or a change undone. */
  pending?: string[]
}
type Hand = <K extends OverrideKey>(key: K) => Override[K] | null | undefined

const r5 = (v: number) => Math.round(v * 1e5) / 1e5
const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null)

// ---- where a graphic is (backend/productions/elements.py center, placed) ---------------------

export function centerOf(el: Record<string, any>): [number, number] {
  if (el.box) return [el.box[0] + el.box[2] / 2, el.box[1] + el.box[3] / 2]
  if (el.type === 'arrow') return [(el.start[0] + el.end[0]) / 2, (el.start[1] + el.end[1]) / 2]
  return el.at ? [el.at[0], el.at[1]] : [0.5, 0.5]
}

/** Moved so its middle goes from `from` to `to`, and grown by `k` about it. */
function placed(el: Record<string, any>, from: readonly number[], to: readonly number[], k: number): Record<string, any> {
  const at = ([x, y]: number[]) => [r5(to[0] + (x - from[0]) * k), r5(to[1] + (y - from[1]) * k)]
  const out = { ...el }
  if (el.box) out.box = [...at(el.box), r5(el.box[2] * k), r5(el.box[3] * k)]
  if (el.type === 'arrow') { out.start = at(el.start); out.end = at(el.end) }
  if (el.at) out.at = at(el.at)
  return out
}

/** The point a graphic is moved and sized about, before it was. */
export const middleOf = (it: GraphicItem) => (it.base as { center?: [number, number] } | null | undefined)?.center || centerOf(it.element)

/** A graphic's settings as they were before it was moved and sized by hand. */
export function settingsOf(it: GraphicItem): GraphicItem['element'] {
  const middle = middleOf(it)
  return it.placed || (it.size || 1) !== 1 ? placed(it.element, it.placed || middle, middle, 1 / (it.size || 1)) as GraphicItem['element'] : { ...it.element }
}

const PARTS = new Set(['stroke', 'glow', 'shadow'])
function withSettings(el: Record<string, any>, hand: Record<string, any>) {
  const out = { ...el }
  for (const [k, v] of Object.entries(hand)) {
    if (v === false && (PARTS.has(k) || k === 'fill' || k === 'panel' || k === 'track')) out[k] = null
    else out[k] = PARTS.has(k) && v && typeof v === 'object' ? { ...(out[k] || {}), ...v } : v
  }
  return out
}

function motionNow(it: Drawn, hand: Motion | null | undefined): Motion | null {
  if (!hand) return it.motion || null
  const keys = { ...(it.motion?.keys || {}) }
  for (const [p, l] of Object.entries(hand.keys || {})) {
    if (l?.length) keys[p] = l
    else delete keys[p]
  }
  const motion: Motion = { ...(it.motion || {}), ...(hand.by ? { by: hand.by } : {}), keys }
  for (const side of ['enter', 'exit'] as const) {
    const way = hand[side]
    if (way !== undefined) motion[side] = way && { ...way, dur: way.dur ?? presetLength(way.kind) }
  }
  return motion
}

/** Which of the hand's keys this looks at. */
const KEYS = ['text', 'element', 'size', 'position', 'align', 'look', 'style', 'fade', 'motion', 'in_delta', 'out_delta', 'dur_delta', 'shift'] as const

/** `it` with what `hand` says of it by now; the very same item when the program knows all of it. */
export function effective<T extends Drawn>(it: T, hand: Hand): Effective<T> {
  const was = (it.ov || {}) as Override
  const now: Record<string, any> = {}
  for (const k of KEYS) if (!same(hand(k), was[k])) now[k] = hand(k) ?? null
  if (!Object.keys(now).length) return it
  const out: any = { ...it, ov: { ...was, ...now } }
  const num = (k: 'in_delta' | 'out_delta' | 'dur_delta' | 'shift') => (k in now ? (Number(now[k]) || 0) - (Number(was[k]) || 0) : 0)
  out.start = it.start + num('shift') + num('in_delta')
  out.duration = Math.max(0, it.duration + num('out_delta') - num('in_delta') + num('dur_delta'))
  const base = (it.base || {}) as { text?: string; position?: [number, number] | null }
  if ('text' in now) out.text = now.text ?? base.text ?? it.text
  if ('align' in now && now.align) out.align = now.align
  if ('size' in now) out.size = now.size ?? 1
  if ('position' in now) out.placed = now.position ?? (it.kind === 'text' ? base.position ?? null : null)
  if (it.kind === 'graphic' && ('element' in now || 'size' in now || 'position' in now)) {
    const el = withSettings(settingsOf(it), now.element || {})
    const center = centerOf(el)
    out.base = { ...it.base, center }
    out.element = placed(el, center, out.placed || center, out.size || 1)
  }
  if ('look' in now) { out.look = now.look ?? it.look; out.restyled = true }
  if ('style' in now && now.style && it.look_style) out.look_style = mergeStyle(it.look_style, now.style)
  if ('motion' in now) {
    out.motion = motionNow(it, now.motion)
    const [a, b] = [(was.motion || {}) as Partial<Motion>, (now.motion || {}) as Partial<Motion>]
    // Lists undone, and those of the ways in and out that were and will be; one the hand wrote is known.
    const ways = (['enter', 'exit'] as const).filter(side => !same(a[side], b[side]))
      .flatMap(side => (b[side] === undefined ? Object.keys(it.motion?.keys || {}) : [...Object.keys(presetKeys(side, it.motion?.[side])), ...Object.keys(presetKeys(side, b[side]))]))
    const waited = [...new Set([...Object.keys(a.keys || {}), ...ways])].filter(p => !(p in (b.keys || {})))
    if (waited.length) out.pending = waited
  }
  return out
}

// ---- shots, cards, pictures on top and sounds ------------------------------------------------

export type Part = VisualItem | CardItem | AudioItem
/** Values the program is given back when the hand lets go of them: they are in `base`. */
const VALUES = ['volume_db', 'gain_db', 'mute', 'opacity', 'fade_in', 'fade_out', 'adjust', 'move', 'transition', 'color'] as const
const TIMES = ['in_delta', 'out_delta', 'dur_delta', 'from_delta', 'to_delta', 'shift', 'freeze', 'speed', 'trim_take'] as const
const PART_KEYS = [...VALUES, 'frame', 'duck', ...TIMES] as const

/** The same for a part that is not drawn: its settings, and how long it is with the trims and the speed it has by now. Where the parts after it start only the program knows. */
export function effectivePart<T extends Part>(it: T, hand: Hand, doc: Pick<Timeline, 'fps' | 'duration'>): T {
  const was = (it.ov || {}) as Override
  const now: Record<string, any> = {}
  for (const k of PART_KEYS) if (!same(hand(k), was[k])) now[k] = hand(k) ?? null
  if (!Object.keys(now).length) return it
  const base = (it.base || {}) as Record<string, any>
  const out: any = { ...it, ov: { ...was, ...now } }
  for (const k of VALUES) if (k in now) out[k] = now[k] ?? base[k] ?? (k === 'mute' ? false : k === 'adjust' || k === 'move' ? null : out[k])
  if (out.adjust && !Object.keys(out.adjust).length) out.adjust = null
  // The program frames a picture without zooming in.
  if ('frame' in now) out.frame = { ...out.frame, zoom: 1, x: 0, y: 0, ...now.frame }
  if (TIMES.some(k => k in now)) Object.assign(out, timesNow(it, out, now, doc))
  return out
}

function timesNow(it: Part, out: Part, now: Record<string, any>, { fps, duration }: Pick<Timeline, 'fps' | 'duration'>): Partial<VisualItem> {
  const base = (it.base || {}) as Record<string, number>
  const by = (k: 'dur_delta' | 'from_delta' | 'to_delta' | 'shift') => (k in now ? (Number(now[k]) || 0) - (Number(it.ov?.[k]) || 0) : 0)
  if (it.kind === 'audio') {
    const [a, b] = [ownSoundTrims(it), ownSoundTrims(out as AudioItem)]
    const start = Math.max(0, it.start + by('shift') + b.in - a.in)
    const src_in = it.src_in + b.in - a.in
    // One the end of the video cuts off goes on past what is heard of it.
    const cut = it.start + it.duration > duration - 1.5 / fps && base.src_out + a.out > it.src_out
    const length = Math.max(0, Math.min((cut ? base.src_out + a.out : it.src_out) + b.out - a.out - src_in, duration - start))
    return { start, duration: length, src_in, src_out: src_in + length }
  }
  if (it.track === 'V2') return { start: it.start + by('from_delta'), duration: Math.max(0, it.duration + by('to_delta') - by('from_delta')) }
  if (it.kind !== 'clip' || it.hold) return { duration: Math.max(1 / fps, it.duration + by('dur_delta')) }
  const [a, b] = [ownTrims(it), ownTrims(out)]
  const old = it.speed || 1
  const speed = !('speed' in now) ? old : now.speed ?? ((base.src_out - base.src_in) / base.duration || 1)
  const held = Number(it.freeze) || 0
  const freeze = 'freeze' in now ? Number(now.freeze) || 0 : held
  const src_in = it.src_in + b.inDelta - a.inDelta
  // One that ends at a time of the video plays more or less of its clip at another speed, and stays as long.
  const window = it.until && speed !== old
    ? it.duration - held + (b.outDelta - b.inDelta - (a.outDelta - a.inDelta) * (speed / old)) / speed
    : (it.src_out + b.outDelta - a.outDelta - src_in) / speed
  const length = Math.max(1 / fps, snapToFrame(window, fps))
  return { speed, freeze, src_in, src_out: src_in + length * speed, duration: length + freeze }
}
