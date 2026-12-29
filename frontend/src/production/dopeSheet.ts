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
export interface SheetKey extends KeyRef {
  name: string
  at: number
  /** Past the item's end (it was made shorter): drawn at the end, where it can be taken hold of. */
  past: boolean
  /** Where it really is, when it is past the end; else `at`. */
  real: number
  value: number | string
  ease: string
}

const r4 = (v: number) => Math.round(v * 1e4) / 1e4
const listOf = (it: Animated, prop: string) => ((it.motion?.keys?.[prop] || []) as Key[])

/** One moment: a key held to the end from its end sits 0.0001 s before it, and both are the end. */
const sameTime = (a: number, b: number) => Math.abs(a - b) < 1.5e-4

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
      out.push({ ...ref, name: refName(ref), at: it.start + shownTime(k[0], it.duration), past: keyTime(k[0], it.duration) > it.duration + 1e-4, real: it.start + keyTime(k[0], it.duration), value: k[1], ease: k[2] })
    })
  }
  return out
}

/** The keys of one property drawn in the same place as this one, in time order: after the end, several share it. */
export function stackOf(keys: readonly SheetKey[], name: string): SheetKey[] {
  const k = keys.find(x => x.name === name)
  return k ? keys.filter(x => sameTime(x.at, k.at)).sort((a, b) => a.real - b.real || a.i - b.i) : []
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

/** Where a key is drawn and moved from, seconds into its item: one past the item's end is held at its end. */
export const shownTime = (t: number, dur: number) => Math.min(dur, keyTime(t, dur))

/** How far the keys can go together, earlier (negative) and later, without leaving their items. */
export function moveRange(items: readonly Animated[], refs: readonly KeyRef[]): [number, number] {
  let lo = -Infinity
  let hi = Infinity
  for (const r of refs) {
    const it = items.find(i => i.id === r.id)
    const k = it && listOf(it, r.prop)[r.i]
    if (!it || !k) continue
    const at = shownTime(k[0], it.duration)
    lo = Math.max(lo, -at)
    hi = Math.min(hi, it.duration - at)
  }
  return [lo === -Infinity ? 0 : lo, hi === Infinity ? 0 : hi]
}

/** What a change writes, and the keys picked after it with what each will hold. */
export interface KeyChange { lists: KeyLists; picks: PickedKey[] }
export interface PickedKey { ref: KeyRef; key: Key }

const copy = (k: readonly [number, number | string, string]): Key => [k[0], k[1], k[2]]

/**
 * The keys `dt` seconds later (earlier when negative), kept inside their items; a key counted from
 * the end still is. A key that lands on the moment of a key of its property that stayed takes its place;
 * of several that land together (they were past the end), the last one stays.
 */
export function movedKeys(items: readonly Animated[], refs: readonly KeyRef[], dt: number): KeyChange {
  const [lo, hi] = moveRange(items, refs)
  const d = Math.min(hi, Math.max(lo, dt))
  const out: KeyChange = { lists: {}, picks: [] }
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    out.lists[id] = {}
    for (const [prop, picked] of props) {
      const list = listOf(it, prop)
      const moved = new Map<number, Key>()
      const inTime = [...picked].filter(i => list[i]).sort((a, b) => keyTime(list[a][0], it.duration) - keyTime(list[b][0], it.duration) || a - b)
      for (const i of inTime) {
        const k = list[i]
        const at = Math.min(it.duration, Math.max(0, shownTime(k[0], it.duration) + d))
        // Counted from the end, it stays so: a longer item keeps it at the same distance from its end.
        const key: Key = [k[0] >= 0 ? r4(at) : Math.min(-0.0001, r4(at - it.duration)), k[1], k[2]]
        for (const [j, other] of moved) if (sameTime(keyTime(other[0], it.duration), keyTime(key[0], it.duration))) moved.delete(j)
        moved.set(i, key)
      }
      const landed = [...moved.values()].map(k => keyTime(k[0], it.duration))
      const next: Key[] = []
      list.forEach((k, i) => {
        const m = moved.get(i)
        if (m) {
          out.picks.push({ ref: { id, prop, i: next.length }, key: m })
          next.push(m)
        } else if (!picked.has(i) && !landed.some(at => sameTime(at, keyTime(k[0], it.duration)))) next.push(copy(k))
      })
      out.lists[id][prop] = next
    }
  }
  return out
}

export function removedKeys(items: readonly Animated[], refs: readonly KeyRef[]): KeyChange {
  const lists: KeyLists = {}
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    lists[id] = {}
    for (const [prop, picked] of props) lists[id][prop] = listOf(it, prop).filter((_, i) => !picked.has(i)).map(copy)
  }
  return { lists, picks: [] }
}

export function easedKeys(items: readonly Animated[], refs: readonly KeyRef[], how: string): KeyChange {
  const out: KeyChange = { lists: {}, picks: [] }
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    out.lists[id] = {}
    for (const [prop, picked] of props) {
      out.lists[id][prop] = listOf(it, prop).map((k, i) => {
        if (!picked.has(i)) return copy(k)
        const key: Key = [k[0], k[1], how]
        out.picks.push({ ref: { id, prop, i }, key })
        return key
      })
    }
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
    // An ease that overshoots goes past the two colors, not past what a channel holds.
    const at = (i: number) => Math.min(255, Math.max(0, Math.round(ch(sa, i) + (ch(sb, i) - ch(sa, i)) * p)))
    return `#${[0, 1, 2].map(i => at(i).toString(16).padStart(2, '0')).join('').toUpperCase()}`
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

/** The ranges the program takes for each property (backend/productions/motion.py LIMITS). */
export const LIMITS: Record<string, [number, number]> = {
  x: [-2, 2], y: [-2, 2], scale: [0, 20], rotation: [-3600, 3600], opacity: [0, 1], blur: [0, 2], tracking: [-200, 1000],
  reveal: [0, 1], draw: [0, 1], progress: [0, 1],
}

/** A value as the program takes it: inside its property's range, a color as "#RRGGBB". */
export function storable(prop: string, v: number | string): number | string {
  if (prop === 'color') {
    let c = String(v).trim().toUpperCase()
    if (/^#[0-9A-F]{3}$/.test(c)) c = `#${[...c.slice(1)].map(ch => ch + ch).join('')}`
    return /^#[0-9A-F]{6}$/.test(c) ? c : '#FFFFFF'
  }
  const n = Number(v)
  const [lo, hi] = LIMITS[prop] || [-Infinity, Infinity]
  return r4(Math.min(hi, Math.max(lo, Number.isFinite(n) ? n : 0)))
}

/** A key added at `rel` seconds into the item, at the value the property has there, at the end of its list. */
export function addedKey(it: Animated, prop: string, rel: number): KeyChange {
  const t = r4(Math.max(0, Math.min(it.duration, rel)))
  const list = listOf(it, prop).map(copy)
  // One key at a moment: there already, nothing to add.
  if (list.some(k => sameTime(keyTime(k[0], it.duration), t))) return { lists: {}, picks: [] }
  const key: Key = [t, storable(prop, valueNow(it, prop, t)), 'smooth']
  return { lists: { [it.id]: { [prop]: [...list, key] } }, picks: [{ ref: { id: it.id, prop, i: list.length }, key }] }
}

/** Two changes to different properties, as one. */
export function joined(a: KeyChange, b: KeyChange): KeyChange {
  const lists: KeyLists = { ...a.lists }
  for (const [id, l] of Object.entries(b.lists)) lists[id] = { ...(lists[id] || {}), ...l }
  return { lists, picks: [...a.picks, ...b.picks] }
}

/** How a key is told apart from the others of its list. */
export const keySig = (k: readonly [number, number | string, string]) => JSON.stringify([r4(Number(k[0])), typeof k[1] === 'number' ? r4(k[1]) : String(k[1]).toUpperCase(), k[2]])

/**
 * The picks again over new lists: a list as it was `before` keeps its picks; in one that changed, each is
 * found by what its key holds, and a key that can't be told apart from another, or is gone, is let go.
 */
export function remapPicks(items: readonly Animated[], before: readonly Animated[], picks: ReadonlyArray<{ ref: KeyRef; sig: string }>): Array<{ ref: KeyRef; sig: string }> {
  const out: Array<{ ref: KeyRef; sig: string }> = []
  for (const p of picks) {
    const it = items.find(i => i.id === p.ref.id)
    if (!it) continue
    const list = listOf(it, p.ref.prop)
    const old = before.find(i => i.id === p.ref.id)
    const same = !!old && listOf(old, p.ref.prop).map(keySig).join() === list.map(keySig).join()
    if (same && list[p.ref.i] && keySig(list[p.ref.i]) === p.sig) { out.push(p); continue }
    const at = list.map((k, i) => (keySig(k) === p.sig ? i : -1)).filter(i => i >= 0)
    if (at.length === 1) out.push({ ref: { ...p.ref, i: at[0] }, sig: p.sig })
  }
  return out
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
