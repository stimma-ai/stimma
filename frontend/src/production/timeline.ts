// Pure time math over a timeline document: formatting, lookups, trims and
// gains. No DOM, no Vue, so it runs under the plain node test runner.
import type { AudioItem, CardItem, Override, OverrideKey, Timeline, TimelineItem, Transition, VisualItem } from './types'

export const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v))
export const dbToGain = (db: number) => Math.pow(10, db / 20)

/** The shortest a main-track item may be trimmed to, in timeline seconds. */
export const MIN_LENGTH = 0.2

/** `m:ss.s` for the transport, `m:ss.ss` with `fine`. */
export function formatClock(t: number, fine = false): string {
  const s = Math.max(0, Number.isFinite(t) ? t : 0)
  const digits = fine ? 2 : 1
  // Round first so 59.96 reads 1:00.0, not 0:60.0.
  const scaled = Math.round(s * 10 ** digits) / 10 ** digits
  const m = Math.floor(scaled / 60)
  const sec = scaled - m * 60
  return `${m}:${sec.toFixed(digits).padStart(3 + digits, '0')}`
}

/** `m:ss`, to the nearest second: how a stretch of the video is named. */
export function formatShort(t: number): string {
  const s = Math.max(0, Math.round(Number.isFinite(t) ? t : 0))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

export function formatSeconds(n: number): string {
  const v = Number.isFinite(n) ? n : 0
  return `${(Math.round(v * 100) / 100).toFixed(Math.abs(v) < 10 ? 2 : 1)} s`
}

export function formatDb(db: number): string {
  const v = Math.round((Number(db) || 0) * 10) / 10
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v)} dB`
}

// ---- lookups -------------------------------------------------------------------------

export interface Rows { overlay: VisualItem[]; main: Array<VisualItem | CardItem>; text: TimelineItem[]; audio: AudioItem[] }

/** The document's tracks sorted into the strip's rows. */
export function rowsOf(doc: Timeline | null | undefined): Rows {
  const rows: Rows = { overlay: [], main: [], text: [], audio: [] }
  if (!doc) return rows
  const video = doc.tracks.filter(t => t.kind === 'video')
  // Tracks are listed top layer first, so the main track is the last video track.
  const main = video.find(t => t.id === 'V1') || video[video.length - 1]
  for (const track of doc.tracks) {
    if (track.kind === 'video') {
      if (track === main) rows.main.push(...(track.items as Array<VisualItem | CardItem>))
      else rows.overlay.push(...(track.items as VisualItem[]))
    } else if (track.kind === 'text') rows.text.push(...track.items)
    else if (track.kind === 'audio') rows.audio.push(...(track.items as AudioItem[]))
  }
  return rows
}

export function allItems(doc: Timeline | null | undefined): TimelineItem[] {
  return doc ? doc.tracks.flatMap(t => t.items) : []
}

export function itemLabel(item: TimelineItem): string {
  if (item.label) return item.label
  if (item.kind === 'text' && item.text) return item.text
  return item.id
}

export const itemEnd = (item: TimelineItem) => item.start + item.duration

/** A main-track item whose length is set directly, not by the media behind it. */
export function isFixedLength(item: TimelineItem): boolean {
  return item.kind === 'card' || item.kind === 'still' || (item.kind === 'clip' && !!item.hold)
}

export function transitionOf(item: TimelineItem): Transition {
  const tr = (item.kind === 'clip' || item.kind === 'still' || item.kind === 'card') ? item.transition : null
  return tr && tr.kind ? tr : { kind: 'cut', duration: 0 }
}

/** What the chat sees when someone refers to an item. */
export function referenceFor(item: TimelineItem, title: string | null | undefined) {
  return {
    kind: 'shot' as const,
    refKey: `video-item:${item.id}`,
    label: `${itemLabel(item)} (${formatShort(item.start)}–${formatShort(itemEnd(item))})`,
    breadcrumb: title || undefined,
  }
}

// ---- pictures and sound --------------------------------------------------------------

/** Where in its take a picture is at timeline time t. */
export function sourceTime(item: VisualItem, t: number): number {
  if (item.kind !== 'clip') return 0
  if (item.hold || !item.speed) return item.src_in
  return clamp(item.src_in + (t - item.start) * item.speed, item.src_in, item.src_out)
}

/** A sound item's gain (linear) at timeline time t: gain, envelope, fades. */
export function gainAt(a: AudioItem, t: number): number {
  let db = a.gain_db || 0
  const env = a.envelope || []
  if (env.length) {
    if (t <= env[0].t) db += env[0].db
    else if (t >= env[env.length - 1].t) db += env[env.length - 1].db
    else {
      for (let i = 1; i < env.length; i++) {
        if (t <= env[i].t) {
          const span = env[i].t - env[i - 1].t
          const k = span > 0 ? (t - env[i - 1].t) / span : 1
          db += env[i - 1].db + k * (env[i].db - env[i - 1].db)
          break
        }
      }
    }
  }
  let g = dbToGain(db)
  const end = a.start + a.duration
  if (a.fade_in > 0) g *= clamp((t - a.start) / a.fade_in, 0, 1)
  if (a.fade_out > 0) g *= clamp((end - t) / a.fade_out, 0, 1)
  return g
}

/** The times where a sound's gain bends, after `from`: where ramps must land. */
export function gainPoints(a: AudioItem, from: number): number[] {
  const end = a.start + a.duration
  const points = [a.start + a.fade_in, ...(a.envelope || []).map(e => e.t), end - a.fade_out, end]
  return [...new Set(points.filter(p => p > from && p <= end))].sort((x, y) => x - y)
}

/** The playhead is in an item: from its start up to its end, and at the video's very end in the last one. */
export function holdsTime(item: TimelineItem, t: number, duration: number): boolean {
  const end = itemEnd(item)
  return t >= item.start - 1e-4 && (t < end - 1e-4 || (t >= duration - 1e-4 && end >= duration - 1e-4))
}

/** The main-track item on screen at t; in a transition, the one coming in. */
export function shotAt(doc: Timeline | null | undefined, t: number): TimelineItem | null {
  const main = rowsOf(doc).main
  for (let i = main.length - 1; i >= 0; i--) if (t >= main[i].start - 1e-4) return main[i]
  return main[0] || null
}

/** The other items that play the same slot, so a take picked for one changes them too. */
export function sharesTake(doc: Timeline | null | undefined, item: TimelineItem): TimelineItem[] {
  const slot = 'slot' in item ? item.slot : null
  return slot ? allItems(doc).filter(i => i.id !== item.id && 'slot' in i && i.slot === slot) : []
}

// ---- cuts --------------------------------------------------------------------------------

/** Where the main track changes shot, with the start and the end. */
export function cutPoints(doc: Timeline | null | undefined): number[] {
  if (!doc) return [0]
  const points = new Set<number>([0, Math.round(doc.duration * 1e6) / 1e6])
  for (const it of rowsOf(doc).main) points.add(Math.round(it.start * 1e6) / 1e6)
  return [...points].sort((a, b) => a - b)
}

/** The next cut after t (dir 1) or before it (dir -1), past half a frame either way. */
export function nextCut(doc: Timeline | null | undefined, t: number, dir: 1 | -1): number {
  const half = 0.5 / (doc?.fps || 24)
  const points = cutPoints(doc)
  if (dir > 0) return points.find(p => p > t + half) ?? points[points.length - 1]
  return [...points].reverse().find(p => p < t - half) ?? 0
}

// ---- the frame grid ------------------------------------------------------------------

const EPS = 1e-6
const r6 = (v: number) => Math.round(v * 1e6) / 1e6

/** The nearest whole timeline frame. */
export function snapToFrame(t: number, fps: number): number {
  const f = fps > 0 ? fps : 24
  return r6(Math.round(t * f) / f)
}

/** The start of the frame on screen at time t. Times come rounded to a microsecond, so one that is a hair under a frame is on it. */
export function frameFloor(t: number, fps: number): number {
  const f = fps > 0 ? fps : 24
  return r6(Math.floor(t * f + 1e-3) / f)
}

/** One frame earlier or later than the frame t is in. */
export function stepFrames(t: number, fps: number, n: number): number {
  const f = fps > 0 ? fps : 24
  return r6((Math.round(t * f) + n) / f)
}

/** A take's own frame rate, falling back to the video's. */
export function takeFps(doc: Timeline | null | undefined, item: { slot?: string; take?: string } | null | undefined): number {
  const take = item?.slot ? doc?.slots?.[item.slot]?.takes?.find(t => t.id === item.take) : null
  return take?.fps && take.fps > 0 ? take.fps : (doc?.fps || 24)
}

/**
 * Where to seek a take to show the frame on screen at source time `s`: the
 * middle of the frame whose display interval contains it, never past the last
 * frame of the window (`until`, exclusive) or of the take.
 */
export function seekTarget(s: number, fps: number, until?: number | null, mediaDuration?: number | null): number {
  const f = fps > 0 ? fps : 24
  let n = Math.floor(s * f + EPS)
  if (until != null && Number.isFinite(until)) n = Math.min(n, Math.ceil(until * f - EPS) - 1)
  if (mediaDuration != null && mediaDuration > 0) n = Math.min(n, Math.ceil(mediaDuration * f - EPS) - 1)
  return Math.max(0, (Math.max(0, n) + 0.5) / f)
}

// ---- laying out the main track ---------------------------------------------------------

export interface MainEntry { id: string; duration: number; transition: Transition }
export interface Placement { id: string; start: number; duration: number; transition: Transition; out: Transition | null }

/** The transition an item asks for, whatever it was shortened to and wherever it sits. */
export function askedTransition(item: TimelineItem): Transition {
  const hand = item.ov?.transition
  let tr: Transition
  if (hand && hand.kind) tr = hand
  else {
    const now = transitionOf(item)
    const program = item.base && typeof item.base === 'object' ? (item.base as any).transition as Transition | undefined : undefined
    // A cut where the program asked for more: the first item, or one with no room for its transition.
    if (now.kind === 'cut' && program?.kind && program.kind !== 'cut') tr = program
    else if (now.asked != null && now.asked > now.duration) tr = { ...now, duration: now.asked }
    // Rounded to a frame, it is still the length the program asked for.
    else if (program?.kind === now.kind && Math.abs((program.duration || 0) - now.duration) < 0.03) tr = { ...now, duration: program.duration }
    else tr = now
  }
  const out: Transition = { kind: tr.kind, duration: tr.kind === 'cut' ? 0 : Number(tr.duration) || 0 }
  if (tr.kind === 'dip') out.color = tr.color || '#000000'
  return out
}

/**
 * Place main-track items one after another the way the program does: a
 * dissolve or wipe overlaps the previous item, a dip does not, and each is
 * shortened to fit the items around it. Starts and lengths stay on frames.
 */
export function layoutMain(entries: MainEntry[], fps: number): Placement[] {
  const f = fps > 0 ? fps : 24
  const out: Placement[] = []
  let cursor = 0
  for (const e of entries) {
    const prev = out[out.length - 1]
    let tr: Transition = prev ? { ...e.transition } : { kind: 'cut', duration: 0 }
    if (tr.kind !== 'cut') {
      const asked = tr.duration
      const frames = (sec: number) => Math.round(sec * f + EPS)
      // A dip is an even number of frames, so each half is whole.
      const want = tr.kind === 'dip' ? 2 * frames(asked / 2) : frames(asked)
      // What the previous item already spends on its own way in is not available here.
      const pt = prev.transition
      const used = pt.kind === 'dissolve' || pt.kind === 'wipe' ? frames(pt.duration) : pt.kind === 'dip' ? frames(pt.duration / 2) : 0
      const room = Math.min(frames(prev.duration) - used, frames(e.duration))
      const fit = Math.max(0, Math.floor(0.8 * room + EPS))
      const limit = tr.kind === 'dip' ? 2 * fit : fit
      const d = Math.min(want, limit) / f
      tr = d > 0 ? { ...tr, duration: r6(d) } : { kind: 'cut', duration: 0 }
      if (d > 0 && limit < want) tr.asked = asked
    } else tr = { kind: 'cut', duration: 0 }
    const start = r6(tr.kind === 'dissolve' || tr.kind === 'wipe' ? cursor - tr.duration : cursor)
    if (prev && tr.kind === 'dip') prev.out = { kind: 'dip', duration: r6(tr.duration / 2), color: tr.color || '#000000' }
    out.push({ id: e.id, start, duration: e.duration, transition: tr, out: null })
    cursor = start + e.duration
  }
  return out
}

export interface Layout {
  /** Where every item sits: id to start and length. */
  at: Record<string, { start: number; duration: number }>
  main: Placement[]
  duration: number
}

/**
 * The timeline as it would be with some main-track items at other lengths or
 * in another order: the main track laid out again, layers and text shown over
 * items following them. Sound and text placed in time stay where they are,
 * unless reordering carries one that sits inside a single shot.
 */
export function previewLayout(doc: Timeline, change: { durations?: Record<string, number>; order?: string[] }): Layout {
  const rows = rowsOf(doc)
  const byId: Record<string, TimelineItem> = Object.fromEntries(rows.main.map(i => [i.id, i]))
  const ids = change.order ? change.order.filter(id => byId[id]) : rows.main.map(i => i.id)
  const entries = ids.map(id => ({ id, duration: change.durations?.[id] ?? byId[id].duration, transition: askedTransition(byId[id]) }))
  const main = layoutMain(entries, doc.fps)
  const at: Layout['at'] = {}
  for (const p of main) at[p.id] = { start: p.start, duration: p.duration }
  const span = (over: string[] | undefined) => {
    const hit = (over || []).map(id => at[id]).filter(Boolean)
    if (!hit.length) return null
    const start = Math.min(...hit.map(h => h.start))
    return { start, duration: Math.max(...hit.map(h => h.start + h.duration)) - start }
  }
  // A text or sound placed in time moves with the one shot it sits inside, when shots move.
  const carried = (it: TimelineItem) => {
    if (!change.order) return null
    const home = rows.main.find(m => it.start >= m.start - EPS && it.start + it.duration <= m.start + m.duration + EPS)
    return home && at[home.id] ? { start: r6(it.start + at[home.id].start - home.start), duration: it.duration } : null
  }
  for (const it of rows.overlay) {
    at[it.id] = span(it.over?.length ? it.over : it.follows ? [it.follows] : []) || { start: it.start, duration: it.duration }
  }
  for (const it of rows.text) {
    const over = it.kind === 'text' ? it.over : undefined
    at[it.id] = (over?.length ? span(over) : carried(it)) || { start: it.start, duration: it.duration }
  }
  for (const it of rows.audio) at[it.id] = carried(it) || { start: it.start, duration: it.duration }
  const last = main[main.length - 1]
  return { at, main, duration: last ? last.start + last.duration : 0 }
}

// ---- trims ---------------------------------------------------------------------------

export type Side = 'start' | 'end'

/** The longest a clip's last frame may be held past its end, in seconds. */
export const MAX_FREEZE = 10

const isClip = (item: TimelineItem): item is VisualItem => item.kind === 'clip' && !item.hold

/** The trims stored on an item, as long as they belong to the take it shows. */
function ownTrims(item: TimelineItem) {
  const ov = item.ov || {}
  const other = isClip(item) && ov.trim_take && ov.trim_take !== item.take
  return {
    inDelta: other ? 0 : Number(ov.in_delta) || 0,
    outDelta: other ? 0 : Number(ov.out_delta) || 0,
    durDelta: Number(ov.dur_delta) || 0,
  }
}

export interface TrimPlan {
  /** The item's length after the trim. */
  duration: number
  /** Seconds of held last frame after it. */
  freeze: number
  /** Its source window after the trim (clips). */
  srcIn: number
  srcOut: number
  /** The hand edits that make it so. */
  edits: Override
  /** False when the drag lands where it started. */
  changed: boolean
  /** True when the drag asked for more than the item can give. */
  limited: boolean
}

/**
 * What moving one edge of a main-track item by `dt` timeline seconds makes:
 * trims ripple, so the item keeps its start and changes length. A clip's ends
 * move its source window, an end past the clip holds its last frame, and
 * anything else changes its length. Lengths land on whole frames.
 */
export function planTrim(item: TimelineItem, side: Side, dt: number, fps: number): TrimPlan {
  const f = fps > 0 ? fps : 24
  const frame = 1 / f
  const D = item.duration
  const minLen = Math.min(D, Math.max(frame, snapToFrame(MIN_LENGTH, f)))
  const trims = ownTrims(item)
  const vi = item as VisualItem
  const srcIn = isClip(item) ? vi.src_in : 0
  const srcOut = isClip(item) ? vi.src_out : 0
  if (!isClip(item)) {
    const want = snapToFrame(side === 'end' ? D + dt : D - dt, f)
    const T = clamp(want, minLen, D + 3600)
    return {
      duration: T, freeze: 0, srcIn, srcOut,
      edits: { dur_delta: r6(trims.durDelta + (T - D)) },
      changed: Math.abs(T - D) > frame / 2, limited: Math.abs(T - want) > frame / 2,
    }
  }
  const speed = vi.speed || 1
  const F = Math.max(0, Number(vi.freeze) || 0)
  const W = Math.max(0, D - F)
  if (side === 'end') {
    const room = vi.media_duration != null ? Math.max(0, (vi.media_duration - srcOut) / speed) : 3600
    const maxT = Math.floor((W + room + MAX_FREEZE) * f + EPS) / f
    const want = snapToFrame(D + dt, f)
    const T = clamp(want, minLen, Math.max(D, maxT))
    const W2 = Math.min(T, W + room)
    const F2 = T - W2 > EPS ? r6(T - W2) : 0
    const out = srcOut + (W2 - W) * speed
    return {
      duration: T, freeze: F2, srcIn, srcOut: out,
      edits: { out_delta: r6(trims.outDelta + (W2 - W) * speed), freeze: F2, trim_take: vi.take },
      changed: Math.abs(T - D) > frame / 2, limited: Math.abs(T - want) > frame / 2,
    }
  }
  // The start: earlier only as far as the take goes back, later only while the window lasts.
  const back = Math.floor((srcIn / speed) * f + EPS) / f
  const want = snapToFrame(dt, f)
  const d = clamp(want, -back, Math.max(0, W - minLen))
  return {
    duration: r6(D - d), freeze: F, srcIn: srcIn + d * speed, srcOut,
    edits: { in_delta: r6(trims.inDelta + d * speed), trim_take: vi.take },
    changed: Math.abs(d) > frame / 2, limited: Math.abs(d - want) > frame / 2,
  }
}

/** How far (timeline seconds) an edge may move: [earliest, latest]. */
export function trimLimits(item: TimelineItem, side: Side, fps = 24): [number, number] {
  const lo = planTrim(item, side, -1e6, fps)
  const hi = planTrim(item, side, 1e6, fps)
  return side === 'end'
    ? [lo.duration - item.duration, hi.duration - item.duration]
    : [item.duration - lo.duration, item.duration - hi.duration]
}

/** The hand edits that make a main-track item `want` seconds long. */
export function lengthEdit(item: TimelineItem, want: number, fps = 24): Override {
  return planTrim(item, 'end', Math.max(MIN_LENGTH, want) - item.duration, fps).edits
}

// ---- reordering ----------------------------------------------------------------------

/** `ids` with `id` taken out and put back at `index` (an index into the rest). */
export function moveTo(ids: readonly string[], id: string, index: number): string[] {
  const rest = ids.filter(x => x !== id)
  const i = clamp(Math.round(index), 0, rest.length)
  return [...rest.slice(0, i), id, ...rest.slice(i)]
}

/** Where a dragged item lands: before the first other item whose middle is past `center`. */
export function dropIndex(main: ReadonlyArray<{ id: string; start: number; duration: number }>, id: string, center: number): number {
  const rest = main.filter(m => m.id !== id)
  let i = 0
  while (i < rest.length && rest[i].start + rest[i].duration / 2 < center) i++
  return i
}

/**
 * The `order` hand edit for a new main-track order: none when it is the
 * program's own, null when that undoes a stored one.
 */
export function orderEdit(doc: Timeline, ids: string[], drafted: boolean): string[] | null | undefined {
  const visible = new Set(ids)
  const program = (doc.order?.program || rowsOf(doc).main.map(m => m.id)).filter(id => visible.has(id))
  const same = program.length === ids.length && program.every((id, i) => id === ids[i])
  if (!same) return ids
  return drafted || doc.order?.hand ? null : undefined
}

// ---- the strip -----------------------------------------------------------------------

/** Ruler spacing in seconds for a given zoom: labels at least ~56px apart. */
export function rulerStep(pps: number): number {
  for (const step of [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300]) if (step * pps >= 56) return step
  return 600
}

/** A ruler label, in one format for the whole ruler: `m:ss`, or `m:ss.s` when ticks are under a second apart. */
export function rulerLabel(s: number, step: number): string {
  return step >= 1 ? formatShort(s) : formatClock(s)
}

// ---- hand changes on one item ---------------------------------------------------------

export interface ChangeGroup { name: string; label: string; keys: OverrideKey[] }

// Each is a property the person changed by hand; its chip takes it back to the program's.
const CHANGE_GROUPS: ChangeGroup[] = [
  { name: 'start', label: 'Start', keys: ['in_delta'] },
  { name: 'end', label: 'End', keys: ['out_delta', 'freeze'] },
  { name: 'length', label: 'Length', keys: ['dur_delta'] },
  { name: 'speed', label: 'Speed', keys: ['speed'] },
  { name: 'framing', label: 'Framing', keys: ['frame', 'crop'] },
  { name: 'transition', label: 'Transition', keys: ['transition'] },
  { name: 'text', label: 'Words', keys: ['text'] },
  { name: 'size', label: 'Size', keys: ['size'] },
  { name: 'position', label: 'Place', keys: ['position'] },
  { name: 'fade', label: 'Fade', keys: ['fade', 'fade_in', 'fade_out'] },
  { name: 'volume', label: 'Volume', keys: ['gain_db', 'volume_db'] },
  { name: 'mute', label: 'Muted', keys: ['mute'] },
]

// Trims made on another take do nothing while this one shows.
const TRIM_KEYS = new Set<string>(['in_delta', 'out_delta', 'freeze'])
// A zero trim or hold is no change at all.
const ZERO_IS_NONE = new Set<string>(['in_delta', 'out_delta', 'freeze', 'dur_delta'])

/** The hand changes applied to an item, grouped as the person thinks of them. */
export function itemChanges(item: TimelineItem): ChangeGroup[] {
  const ov = (item.ov || {}) as Record<string, unknown>
  const otherTake = 'take' in item && typeof ov.trim_take === 'string' && ov.trim_take !== item.take
  const present = new Set<string>(Object.entries(ov).filter(([k, v]) => {
    if (v == null) return false
    if (ZERO_IS_NONE.has(k) && Number(v) === 0) return false
    if (otherTake && TRIM_KEYS.has(k)) return false
    return true
  }).map(([k]) => k))
  return CHANGE_GROUPS
    .map(g => ({ ...g, keys: g.keys.filter(k => present.has(k)) }))
    .filter(g => g.keys.length > 0)
}

export function isEdited(item: TimelineItem): boolean {
  return itemChanges(item).length > 0 || (item.edited?.length ?? 0) > 0
}

/** The program's notes about the video, with items named as the person sees them. */
export function readableWarnings(doc: Timeline | null | undefined): string[] {
  if (!doc?.warnings?.length) return []
  const names: Record<string, string> = Object.fromEntries(allItems(doc).map(i => [i.id, itemLabel(i)]))
  for (const r of doc.removed || []) names[r.id] = r.label || names[r.id] || r.id
  return doc.warnings.map(w => {
    const text = String(w).replace(/'([^']+)'/g, (m, id) => (names[id] ? `“${names[id]}”` : m))
    return text.charAt(0).toUpperCase() + text.slice(1)
  })
}
