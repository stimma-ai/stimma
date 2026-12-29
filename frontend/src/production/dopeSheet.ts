// The dope sheet's arithmetic: every keyframe of the items shown, where it
// sits in the video, and the lists a move, a delete, an ease or a new key
// writes back. Plain data in and out, so the timeline and the tests share it.
//
// A key is named by its item, its property and its place in that property's
// list as the timeline has it. A change writes the whole list of each
// property it touches as a hand edit (the hand's list of a property replaces
// the program's and the presets'), and keeps the order of the list, so the
// names of the keys that were not taken out still hold afterwards.
import type { Edits, Motion, Override } from './types'
import { setOverride } from './edits.ts'
import { DEFAULTS, ease, type Key } from './motion.ts'

/** The properties in the order their rows are shown. */
export const PROP_ORDER = ['opacity', 'x', 'y', 'scale', 'rotation', 'blur', 'color', 'tracking', 'reveal', 'draw', 'progress'] as const
export const PROP_LABELS: Record<string, string> = {
  opacity: 'Opacity', x: 'Across', y: 'Up and down', scale: 'Size', rotation: 'Turn', blur: 'Blur', color: 'Color',
  tracking: 'Spacing', reveal: 'Comes out', draw: 'Draws on', progress: 'Counts up',
}
/** What a new key can be added to when the property has none yet. */
export const ADDABLE = ['opacity', 'x', 'y', 'scale', 'rotation', 'blur', 'tracking', 'reveal', 'draw'] as const
export const EASES = [
  { id: 'smooth', label: 'Smooth' }, { id: 'linear', label: 'Steady' }, { id: 'out', label: 'Slows down' }, { id: 'in', label: 'Speeds up' },
  { id: 'snappy', label: 'Snappy' }, { id: 'overshoot', label: 'Overshoots' }, { id: 'anticipate', label: 'Winds up' },
] as const

/** What the sheet needs of an item: where it is, how long, how it moves, and what the hand already set. */
export interface Animated {
  id: string
  start: number
  duration: number
  motion?: Motion | null
  ov?: Override | null
  look_style?: { tracking?: number; fill?: unknown } | null
}

export interface KeyRef { id: string; prop: string; i: number }
export const refName = (r: KeyRef) => `${r.id}|${r.prop}|${r.i}`
export function parseRef(name: string): KeyRef {
  const [id, prop, i] = name.split('|')
  return { id, prop, i: Number(i) }
}

/** One key as the sheet draws it: `at` in video seconds. */
export interface SheetKey extends KeyRef { name: string; at: number; value: number | string; ease: string }

const r4 = (v: number) => Math.round(v * 1e4) / 1e4
const listOf = (it: Animated, prop: string) => ((it.motion?.keys?.[prop] || []) as Key[])

/** Seconds into the item: a key before the end counts back from it. */
export const keyTime = (t: number, dur: number) => (t >= 0 ? t : Math.max(0, dur + t))

/** The properties of an item that have keys, in row order. */
export function keyedProps(it: Animated): string[] {
  const keys = it.motion?.keys || {}
  const known = PROP_ORDER.filter(p => keys[p]?.length)
  return [...known, ...Object.keys(keys).filter(p => keys[p]?.length && !(PROP_ORDER as readonly string[]).includes(p))]
}

export function keysOf(it: Animated, prop?: string): SheetKey[] {
  const out: SheetKey[] = []
  for (const p of prop ? [prop] : keyedProps(it)) {
    listOf(it, p).forEach((k, i) => {
      const ref = { id: it.id, prop: p, i }
      out.push({ ...ref, name: refName(ref), at: it.start + keyTime(k[0], it.duration), value: k[1], ease: k[2] })
    })
  }
  return out
}

/** The summary row's marks: the item's keys gathered by the moment they are at. */
export function moments(it: Animated): Array<{ at: number; keys: SheetKey[] }> {
  const by = new Map<number, SheetKey[]>()
  for (const k of keysOf(it)) {
    const at = r4(k.at)
    by.set(at, [...(by.get(at) || []), k])
  }
  return [...by.entries()].sort((a, b) => a[0] - b[0]).map(([at, keys]) => ({ at, keys }))
}

/** The new lists by item, then by property: what a change writes back. */
export type KeyLists = Record<string, Record<string, Key[]>>

function group(refs: readonly KeyRef[]) {
  const out = new Map<string, Map<string, Set<number>>>()
  for (const r of refs) {
    if (!out.has(r.id)) out.set(r.id, new Map())
    const props = out.get(r.id)!
    if (!props.has(r.prop)) props.set(r.prop, new Set())
    props.get(r.prop)!.add(r.i)
  }
  return out
}

/** How far the keys can go together, earlier (negative) and later, without leaving their items. */
export function moveRange(items: readonly Animated[], refs: readonly KeyRef[]): [number, number] {
  let lo = -Infinity
  let hi = Infinity
  for (const r of refs) {
    const it = items.find(i => i.id === r.id)
    const k = it && listOf(it, r.prop)[r.i]
    if (!it || !k) continue
    const at = keyTime(k[0], it.duration)
    lo = Math.max(lo, -at)
    hi = Math.min(hi, Math.max(0, it.duration - at))
  }
  return [lo === -Infinity ? 0 : lo, hi === Infinity ? 0 : hi]
}

/** The keys `dt` seconds later (earlier when negative), kept inside their items; a key counted from the end still is. */
export function movedKeys(items: readonly Animated[], refs: readonly KeyRef[], dt: number): KeyLists {
  const [lo, hi] = moveRange(items, refs)
  const d = Math.min(hi, Math.max(lo, dt))
  const out: KeyLists = {}
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    for (const [prop, picked] of props) {
      out[id] = out[id] || {}
      out[id][prop] = listOf(it, prop).map((k, i) => {
        if (!picked.has(i)) return [k[0], k[1], k[2]] as Key
        const at = Math.min(it.duration, Math.max(0, keyTime(k[0], it.duration) + d))
        if (k[0] >= 0) return [r4(at), k[1], k[2]] as Key
        // Counted from the end, it stays so: a longer item keeps it at the same distance from its end.
        return [Math.min(-0.0001, r4(at - it.duration)), k[1], k[2]] as Key
      })
    }
  }
  return out
}

export function removedKeys(items: readonly Animated[], refs: readonly KeyRef[]): KeyLists {
  const out: KeyLists = {}
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    out[id] = {}
    for (const [prop, picked] of props) out[id][prop] = listOf(it, prop).filter((_, i) => !picked.has(i)).map(k => [k[0], k[1], k[2]] as Key)
  }
  return out
}

export function easedKeys(items: readonly Animated[], refs: readonly KeyRef[], how: string): KeyLists {
  const out: KeyLists = {}
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    out[id] = {}
    for (const [prop, picked] of props) out[id][prop] = listOf(it, prop).map((k, i) => [k[0], k[1], picked.has(i) ? how : k[2]] as Key)
  }
  return out
}

/** A property's value when it has no keys. */
export function restValue(it: Animated, prop: string): number | string {
  if (prop === 'tracking') return it.look_style?.tracking ?? 0
  if (prop === 'color') return typeof it.look_style?.fill === 'string' ? (it.look_style.fill as string).toUpperCase() : '#FFFFFF'
  return DEFAULTS[prop] ?? (prop === 'progress' ? 1 : 0)
}

function mix(a: number | string, b: number | string, p: number): number | string {
  if (typeof a === 'string' || typeof b === 'string') {
    const ch = (s: string, i: number) => parseInt(String(s).slice(1 + i * 2, 3 + i * 2), 16) || 0
    const sa = String(a)
    const sb = String(b)
    return `#${[0, 1, 2].map(i => Math.round(ch(sa, i) + (ch(sb, i) - ch(sa, i)) * p).toString(16).padStart(2, '0')).join('').toUpperCase()}`
  }
  return a + (b - a) * p
}

/** A property's value `rel` seconds into the item, colors too (as backend/productions/motion.py has it). */
export function valueNow(it: Animated, prop: string, rel: number): number | string {
  const list = listOf(it, prop)
  if (!list.length) return restValue(it, prop)
  const ks = list.map(k => [keyTime(k[0], it.duration), k[1], k[2]] as [number, number | string, string]).sort((a, b) => a[0] - b[0])
  if (rel <= ks[0][0]) return ks[0][1]
  for (let i = 0; i + 1 < ks.length; i++) {
    const [t0, v0] = ks[i]
    const [t1, v1, e1] = ks[i + 1]
    if (rel < t1) return t1 - t0 <= 1e-9 ? v1 : mix(v0, v1, ease(e1, (rel - t0) / (t1 - t0)))
  }
  return ks[ks.length - 1][1]
}

/** A key added at `rel` seconds into the item, at the value the property has there, at the end of its list. */
export function addedKey(it: Animated, prop: string, rel: number): KeyLists {
  const t = r4(Math.max(0, Math.min(it.duration, rel)))
  const list = listOf(it, prop).map(k => [k[0], k[1], k[2]] as Key)
  // One key at a moment: there already, nothing to add.
  if (list.some(k => Math.abs(keyTime(k[0], it.duration) - t) < 1e-4)) return {}
  const now = valueNow(it, prop, t)
  return { [it.id]: { [prop]: [...list, [t, typeof now === 'number' ? r4(now) : now, 'smooth']] } }
}

/** Where a dragged key lands: on the playhead, another key or a beat within `snapPx`, else on a frame; `free` leaves it where it is put. */
export function snapDt(at: number, dt: number, opts: { stops: readonly number[]; pps: number; snapPx: number; fps: number; free?: boolean }): number {
  const want = at + dt
  if (opts.free) return r4(dt)
  let best: number | null = null
  for (const s of opts.stops) {
    const px = Math.abs(want - s) * opts.pps
    if (px < opts.snapPx && (best == null || px < Math.abs(want - best) * opts.pps)) best = s
  }
  const fps = opts.fps > 0 ? opts.fps : 24
  const to = best ?? Math.round(want * fps) / fps
  return r4(to - at)
}

/** The keys inside a box on the sheet: between two times, on the rows picked. */
export function keysInBox(keys: readonly SheetKey[], from: number, to: number): SheetKey[] {
  const [a, b] = from <= to ? [from, to] : [to, from]
  return keys.filter(k => k.at >= a - 1e-6 && k.at <= b + 1e-6)
}

/** The hand's motion of an item with new lists for some properties; its ways in and out and the rest stay. */
export function withLists(was: Motion | Record<string, any> | null | undefined, lists: Record<string, Key[]>): Record<string, any> {
  const base = was && typeof was === 'object' ? JSON.parse(JSON.stringify(was)) : {}
  base.keys = { ...(base.keys || {}), ...Object.fromEntries(Object.entries(lists).map(([p, l]) => [p, l.map(k => [k[0], k[1], k[2]])])) }
  return base
}

/** The draft with `lists` written over each item's hand motion. */
export function applyLists(e: Edits, items: readonly Animated[], lists: KeyLists): Edits {
  let next = e
  for (const [id, props] of Object.entries(lists)) {
    if (!Object.keys(props).length) continue
    const it = items.find(i => i.id === id)
    // What is in the draft is newest; else what came saved with the item.
    const draft = e.overrides[id]?.motion
    const was = draft !== undefined ? draft : (it?.ov?.motion ?? null)
    next = setOverride(next, id, 'motion', withLists(was, props) as any)
  }
  return next
}
