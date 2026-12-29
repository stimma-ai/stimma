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
  /** Outside the item (it was made shorter): drawn at its edge, where it can be taken hold of. */
  past: boolean
  /** Where it really is, when it is outside; else `at`. */
  real: number
  value: number | string
  ease: string
}

const r4 = (v: number) => Math.round(v * 1e4) / 1e4
const listOf = (it: Animated, prop: string) => marked(it, prop, (it.motion?.keys?.[prop] || []) as Key[])

/** One place on the sheet: a key held to the end from its end sits 0.0001 s before it, and both are the end. */
const samePlace = (a: number, b: number) => Math.abs(a - b) < 1.5e-4
/** One moment of the video: no more than half a frame apart. */
const sameTime = (a: number, b: number, fps: number) => Math.abs(a - b) <= 0.5 / (fps > 0 ? fps : 24) + 1e-6

/** Seconds into the item: a key before the end counts back from it. */
export const keyTime = (t: number, dur: number) => Math.max(0, realTime(t, dur))
/** Where a key really is, even when its item got so short that this is outside it. */
export const realTime = (t: number, dur: number) => (t >= 0 ? t : dur + t)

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
      out.push({ ...ref, name: refName(ref), at: it.start + shownTime(k[0], it.duration), past: Math.abs(realTime(k[0], it.duration) - shownTime(k[0], it.duration)) > 1e-4, real: it.start + realTime(k[0], it.duration), value: k[1], ease: k[2] })
    })
  }
  return out
}

/** The keys of one property drawn in the same place as this one, in time order: after the end, several share it. */
export function stackOf(keys: readonly SheetKey[], name: string): SheetKey[] {
  const k = keys.find(x => x.name === name)
  return k ? keys.filter(x => samePlace(x.at, k.at)).sort((a, b) => a.real - b.real || a.i - b.i) : []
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

/** Where a key is drawn, seconds into its item: one outside the item is held at its edge. */
export const shownTime = (t: number, dur: number) => Math.min(dur, keyTime(t, dur))

/** How far the keys can go together, earlier (negative) and later, without one in its item leaving it. */
export function moveRange(items: readonly Animated[], refs: readonly KeyRef[]): [number, number] {
  let lo = -Infinity
  let hi = Infinity
  for (const r of refs) {
    const it = items.find(i => i.id === r.id)
    const k = it && listOf(it, r.prop)[r.i]
    if (!it || !k) continue
    const at = realTime(k[0], it.duration)
    // One outside only comes in, and goes no further than the other edge.
    if (at >= 0) lo = Math.max(lo, -at)
    if (at <= it.duration) hi = Math.min(hi, it.duration - at)
  }
  return [lo === -Infinity ? 0 : lo, hi === Infinity ? 0 : hi]
}

/** How far the keys really go when the one taken hold of is dragged `dt` from where it is drawn: one outside its item comes in from its edge. */
export function reach(grabbed: { at: number; real: number }, dt: number): number {
  const off = grabbed.real - grabbed.at
  if (Math.abs(off) < 1e-4) return dt
  return Math.abs(dt) < 1e-6 || Math.sign(dt) === Math.sign(off) ? 0 : dt - off
}

/** What a change writes, and the keys picked after it with what each will hold. */
export interface KeyChange { lists: KeyLists; picks: PickedKey[] }
export interface PickedKey { ref: KeyRef; key: Key }

const copy = (k: Readonly<Key>): Key => [...k] as Key
/** A key with another time, value or ease: where it came from stays with it, and one of the program's own is the hand's now. */
const turned = (k: Readonly<Key>, t: number, v: number | string, e: string): Key => [t, v, e, k[3] || 'hand']

/**
 * The keys `dt` seconds later (earlier when negative), as far apart as they were, where they really are;
 * a key counted from the end still is. One that lands on the moment of a key of its property that stayed
 * takes its place.
 */
export function movedKeys(items: readonly Animated[], refs: readonly KeyRef[], dt: number, fps: number): KeyChange {
  const [lo, hi] = moveRange(items, refs)
  const d = Math.min(hi, Math.max(lo, dt))
  const out: KeyChange = { lists: {}, picks: [] }
  for (const [id, props] of group(refs)) {
    const it = items.find(i => i.id === id)
    if (!it) continue
    const dur = it.duration
    out.lists[id] = {}
    for (const [prop, picked] of props) {
      const list = listOf(it, prop)
      const moved = new Map<number, Key>()
      const inTime = [...picked].filter(i => list[i]).sort((a, b) => realTime(list[a][0], dur) - realTime(list[b][0], dur) || a - b)
      for (const i of inTime) {
        const k = list[i]
        const at = realTime(k[0], dur) + d
        // Counted from the end, it stays so: a longer item keeps it at the same distance from its end.
        const key = turned(k, k[0] >= 0 ? r4(Math.max(0, at)) : Math.min(-0.0001, r4(at - dur)), k[1], k[2])
        // Two that were at one moment already are one, the last.
        for (const [j, other] of moved) if (sameTime(realTime(other[0], dur), realTime(key[0], dur), fps)) moved.delete(j)
        moved.set(i, key)
      }
      const landed = [...moved.values()].map(k => realTime(k[0], dur))
      const next: Key[] = []
      list.forEach((k, i) => {
        const m = moved.get(i)
        if (m) {
          out.picks.push({ ref: { id, prop, i: next.length }, key: m })
          next.push(m)
        } else if (!picked.has(i) && !landed.some(at => sameTime(at, realTime(k[0], dur), fps))) next.push(copy(k))
      })
      out.lists[id][prop] = next
    }
  }
  return out
}

/** One key's time (as stored), value or ease changed; the rest of its list as it is. */
export function changedKey(it: Animated, prop: string, i: number, change: { t?: number; v?: number | string; e?: string }): KeyChange {
  const list = listOf(it, prop).map(copy)
  const k = list[i]
  if (!k) return { lists: {}, picks: [] }
  list[i] = turned(k, change.t != null ? r4(change.t) : k[0], change.v != null ? storable(prop, change.v) : k[1], change.e ?? k[2])
  return { lists: { [it.id]: { [prop]: list } }, picks: [{ ref: { id: it.id, prop, i }, key: list[i] }] }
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
        const key = turned(k, k[0], k[1], how)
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

/** A key added at `rel` seconds into the item, at the value the property has there; where there is one already, that one picked. */
export function addedKey(it: Animated, prop: string, rel: number, fps: number): KeyChange {
  const t = r4(Math.max(0, Math.min(it.duration, rel)))
  const list = listOf(it, prop).map(copy)
  const off = (k: Key) => Math.abs(realTime(k[0], it.duration) - t)
  const near = list.map((k, i) => ({ k, i })).filter(({ k }) => sameTime(realTime(k[0], it.duration), t, fps)).sort((a, b) => off(a.k) - off(b.k))[0]
  if (near) return { lists: {}, picks: [{ ref: { id: it.id, prop, i: near.i }, key: near.k }] }
  const key: Key = [t, storable(prop, valueNow(it, prop, t)), 'smooth', 'hand']
  const later = list.findIndex(k => realTime(k[0], it.duration) > t)
  const i = later < 0 ? list.length : later
  list.splice(i, 0, key)
  return { lists: { [it.id]: { [prop]: list } }, picks: [{ ref: { id: it.id, prop, i }, key }] }
}

/** Two changes to different properties, as one. */
export function joined(a: KeyChange, b: KeyChange): KeyChange {
  const lists: KeyLists = { ...a.lists }
  for (const [id, l] of Object.entries(b.lists)) lists[id] = { ...(lists[id] || {}), ...l }
  return { lists, picks: [...a.picks, ...b.picks] }
}

/** How a key is told apart from the others of its list. */
export const keySig = (k: Readonly<Key>) => JSON.stringify([r4(Number(k[0])), typeof k[1] === 'number' ? r4(k[1]) : String(k[1]).toUpperCase(), k[2]])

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
  base.keys = { ...(base.keys || {}), ...Object.fromEntries(Object.entries(lists).map(([p, l]) => [p, l.map(copy)])) }
  return base
}

/** The draft with `lists` written over each item's motion by hand, which `hand` gives as it is now. */
export function applyLists(e: Edits, hand: (id: string) => Motion | null | undefined, lists: KeyLists): Edits {
  let next = e
  for (const [id, props] of Object.entries(lists)) {
    if (Object.keys(props).length) next = setOverride(next, id, 'motion', withLists(hand(id), props) as any)
  }
  return next
}

/** How an item moves, as motion by hand for a copy of it: its ways in and out, and the lists the program or the hand wrote. */
export function motionForCopy(it: Animated): Override['motion'] | null {
  const m = it.motion
  if (!m) return null
  const keys: Record<string, Key[]> = {}
  for (const p of new Set([...Object.keys(m.own || {}), ...Object.keys(it.ov?.motion?.keys || {})])) keys[p] = listOf(it, p).map(k => turned(k, k[0], k[1], k[2]))
  return { enter: m.enter ?? null, exit: m.exit ?? null, ...(m.by ? { by: m.by } : {}), ...(m.times ? { times: m.times } : {}), keys }
}

// ---- ways in and out over keys of the hand ------------------------------------------------

export interface Preset { kind: string; dur?: number; from?: string; delay?: number; ease?: string }
type Side = 'enter' | 'exit'
/** The ways in that bring words out bit by bit: each says how itself. */
export const REVEALS = ['wipe', 'typewriter', 'words', 'letters']

/** Seconds a way in or out takes when nobody says. */
export const presetLength = (kind: string) => ({ typewriter: 1, words: 0.9, letters: 0.8, draw: 1.2 } as Record<string, number>)[kind] ?? 0.5

/** The keyframes a way in or out writes, by property, first and last (backend/productions/motion.py preset). */
export function presetKeys(side: Side, spec: Preset | null | undefined, tracking = 0): Record<string, [Key, Key]> {
  if (!spec) return {}
  const enter = side === 'enter'
  const dur = spec.dur ?? presetLength(spec.kind)
  const delay = spec.delay || 0
  const a = r4(enter ? delay : -(dur + delay))
  const b = r4(enter ? delay + dur : delay ? -delay : -0.0001)
  const e = spec.ease || (enter ? 'out' : 'in')
  const ramp = (hidden: number, shown: number, how = e): [Key, Key] => (enter ? [[a, hidden, 'linear', side], [b, shown, how, side]] : [[a, shown, 'linear', side], [b, hidden, how, side]])
  const [dx, dy] = ({ up: [0, -0.06], down: [0, 0.06], left: [-0.06, 0], right: [0.06, 0] } as Record<string, number[]>)[spec.from || 'down'] || [0, 0.06]
  const s = enter ? 1 : -1
  switch (spec.kind) {
    case 'fade': return { opacity: ramp(0, 1) }
    case 'slide': return { opacity: ramp(0, 1, enter ? 'out' : 'in'), ...(dx ? { x: ramp(s * dx, 0) } : {}), ...(dy ? { y: ramp(s * dy, 0) } : {}) }
    case 'pop': return { opacity: ramp(0, 1, 'out'), scale: ramp(0.6, 1, enter ? 'overshoot' : 'anticipate') }
    case 'blur': return { opacity: ramp(0, 1, 'out'), blur: ramp(0.35, 0) }
    case 'spread': return { opacity: ramp(0, 1, 'out'), tracking: ramp(tracking + 400, tracking) }
    case 'draw': return { draw: ramp(0, 1, 'smooth') }
    default: return REVEALS.includes(spec.kind) ? { reveal: ramp(0, 1, spec.kind === 'typewriter' ? 'linear' : e) } : {}
  }
}

/** For lists without marks: which key is the one a way in or out wrote, though its time, value or ease was changed since; -1 when it is gone. */
function written(list: readonly Key[], key: Key, taken: ReadonlySet<number>, side: Side): number {
  const same = (k: Key, n: number) => (n === 0 ? Math.abs(k[0] - key[0]) < 1e-3 : n === 1 ? k[1] === key[1] : k[2] === key[2])
  const free = list.map((_, i) => i).filter(i => !taken.has(i) && (list[i][0] < 0) === (side === 'exit'))
  // Keys of the hand's own are smooth: one that is not came with the way in or out.
  for (const what of [[0, 1, 2], [1, 2], [0], ...(key[2] === 'smooth' ? [] : [[2]])]) {
    const i = free.find(j => what.every(n => same(list[j], n)))
    if (i != null) return i
  }
  return -1
}

/**
 * A list from before keys said where they came from, with that said: those its ways in and out wrote, as
 * far as they can still be told, and the rest the hand's. What the program wrote itself stays unsaid.
 */
function marked(it: Animated, prop: string, list: Key[], ways: { enter?: Preset | null; exit?: Preset | null } = it.motion || {}): Key[] {
  if (!list.length || list.some(k => k[3]) || it.motion?.own?.[prop]) return list
  const from = new Map<number, Side>()
  for (const side of ['enter', 'exit'] as const) {
    for (const k of presetKeys(side, ways[side], it.look_style?.tracking || 0)[prop] || []) {
      const i = written(list, k, new Set(from.keys()), side)
      if (i >= 0) from.set(i, side)
    }
  }
  return list.map((k, i) => [k[0], k[1], k[2], from.get(i) || 'hand'])
}

/**
 * The lists of the hand when a way in or out is chosen after them: exactly the keys of the way before it
 * make room for the new one's. The person's own keys stay, and one at the moment of a new key is the one
 * there; the program's own at that end of the item go. Only lists the hand or the program wrote are
 * given: the others follow the way in or out by themselves.
 */
export function listsForPreset(it: Animated, hand: Record<string, Key[]>, side: Side, before: Preset | null | undefined, after: Preset | null, fps: number): Record<string, Key[]> {
  const tracking = it.look_style?.tracking || 0
  const now = presetKeys(side, after, tracking)
  const at = (k: Key) => realTime(k[0], it.duration)
  const out: Record<string, Key[]> = {}
  for (const prop of new Set([...Object.keys(presetKeys(side, before, tracking)), ...Object.keys(now)])) {
    const raw = hand[prop] ?? (it.motion?.own?.[prop] as Key[] | undefined)
    if (!raw) continue
    const list = marked(it, prop, raw, { ...it.motion, [side]: before })
    const ramp = now[prop] || []
    const near = 0.5 / (fps > 0 ? fps : 24) + 1e-6
    const rest = list.filter(k => k[3] !== side && (k[3] || !ramp.length || (side === 'enter' ? k[0] < 0 || at(k) > at(ramp[1]) + near : k[0] >= 0 && at(k) < at(ramp[0]) - near)))
    const made = ramp.filter(n => !rest.some(k => k[3] === 'hand' && sameTime(at(k), at(n), fps)))
    if (!hand[prop] && !made.length && rest.length === list.length) continue
    out[prop] = [...rest, ...made].map(copy).sort((a, b) => at(a) - at(b))
  }
  return out
}
