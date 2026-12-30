// Pure time math over a timeline document: formatting, lookups, trims and
// gains. No DOM, no Vue, so it runs under the plain node test runner.
import { END_FADE, SHAPE, type EditPath } from './edits.ts'
import type { Adjust, AudioItem, CardItem, GraphicItem, Move, Override, OverrideKey, Rect, TextItem, Timeline, TimelineItem, Transition, VisualItem } from './types'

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

/** Items that overlap in time, put in as many rows as it takes for none to cover another. The little that a dissolve makes neighbors share does not count. */
export function packRows<T extends { start: number; duration: number }>(items: readonly T[]): T[][] {
  const out: T[][] = []
  for (const it of [...items].sort((a, b) => a.start - b.start)) {
    const row = out.find((r) => {
      const last = r[r.length - 1]
      return last.start + last.duration - it.start <= Math.min(1.2, 0.3 * Math.min(last.duration, it.duration)) + 1e-3
    })
    if (row) row.push(it)
    else out.push([it])
  }
  return out
}

/** A spoken line, labeled with its words. */
export const isSpoken = (a: AudioItem) => !isBed(a) && !/ \(sound\)$/.test(itemLabel(a)) && itemLabel(a).trim().split(/\s+/).length >= 3

/** The spoken line a caption showed the words of, when the caption says something else now. */
export function lineToSay(doc: Timeline | null | undefined, text: TimelineItem | null | undefined): AudioItem | null {
  if (text?.kind !== 'text') return null
  const made = plain((text.base as { text?: string } | null | undefined)?.text)
  const now = plain(text.text)
  if (!made || !now || made === now) return null
  return rowsOf(doc).audio.find(a => isSpoken(a) && plain(itemLabel(a)) === made && overlap(a, text)) || null
}
const plain = (s: unknown) => String(s ?? '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim()
const overlap = (a: TimelineItem, b: TimelineItem) => a.start < b.start + b.duration && a.start + a.duration > b.start

/** Whether a voice has captions: its own, or words over it that say the same. */
export function hasCaptions(doc: Timeline | null | undefined, voice: TimelineItem): boolean {
  return rowsOf(doc).text.some(t => (isCaptions(t) ? t.voice === voice.id
    : t.kind === 'text' && voice.kind === 'audio' && overlap(t, voice) && plain((t.base as { text?: string } | null | undefined)?.text ?? t.text) === plain(itemLabel(voice))))
}

/** Music or a bed of sound, rather than a line or an effect. */
export const isBed = (a: AudioItem) => (a.media_duration || a.duration) >= 12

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

/** The beats of the music, in seconds of the video, from the beats in each recording. */
export function beatTimes(doc: Timeline | null | undefined, beats: Readonly<Record<number, readonly number[] | undefined>>): number[] {
  return rowsOf(doc).audio.flatMap(a => (beats[a.media_id] || [])
    .filter(t => t >= a.src_in - 1e-6 && t <= a.src_out + 1e-6).map(t => a.start + t - a.src_in)).sort((a, b) => a - b)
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
  // A text or sound placed in time moves with the shot it sits in, when shots move; a sound may run on past that shot's end.
  const carried = (it: TimelineItem) => {
    if (!change.order) return null
    const end = it.start + it.duration
    const home = [...rows.main].reverse().find(m => it.start >= m.start - EPS && (end <= m.start + m.duration + EPS
      || (it.kind === 'audio' && (doc.rules ?? 2) >= 2 && it.start < m.start + m.duration - EPS && 2 * it.duration < doc.duration)))
    return home && at[home.id] ? { start: r6(it.start + at[home.id].start - home.start), duration: it.duration } : null
  }
  // Words keep the place within their shots that they have now.
  const now: Record<string, TimelineItem> = Object.fromEntries([...rows.main, ...rows.overlay].map(i => [i.id, i]))
  const spanNow = (over: string[]) => {
    const hit = over.map(id => now[id]).filter(Boolean)
    if (!hit.length) return null
    const start = Math.min(...hit.map(h => h.start))
    return { start, duration: Math.max(...hit.map(h => h.start + h.duration)) - start }
  }
  const within = (it: TimelineItem, over: string[]) => {
    const to = span(over)
    const from = spanNow(over)
    return to && from ? { start: r6(to.start + it.start - from.start), duration: Math.max(MIN_LENGTH, r6(to.duration + it.duration - from.duration)) } : to
  }
  for (const it of rows.overlay) {
    at[it.id] = within(it, it.over?.length ? it.over : it.follows ? [it.follows] : []) || { start: it.start, duration: it.duration }
  }
  for (const it of rows.text) {
    const over = it.kind === 'text' || it.kind === 'graphic' ? it.over : undefined
    at[it.id] = (over?.length ? within(it, over) : carried(it)) || { start: it.start, duration: it.duration }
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

/** What the length carried over from another take comes to, as an offset of this one's end. */
function carriedOut(item: VisualItem): number {
  const out = Number((item.base as { src_out?: number } | null | undefined)?.src_out)
  return Number.isFinite(out) && item.edited?.includes('out_delta') ? r6(item.src_out - out) : 0
}

/** The trims stored on an item, as long as they belong to the take it shows. */
export function ownTrims(item: TimelineItem) {
  const ov = item.ov || {}
  const other = isClip(item) && ov.trim_take && ov.trim_take !== item.take
  return {
    inDelta: other ? 0 : Number(ov.in_delta) || 0,
    // Another take keeps the length the shot was given, from its own start.
    outDelta: other ? carriedOut(item) : Number(ov.out_delta) || 0,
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

/** A cut moved by `dt`: what one shot gains the other loses, and everything else stays where it is. */
export interface RollPlan { moved: number; out: TrimPlan; into: TrimPlan | null }
export function planRoll(out: TimelineItem, into: TimelineItem, dt: number, fps: number): RollPlan {
  const held = (it: TimelineItem) => Math.max(0, Number((it as VisualItem).freeze) || 0)
  // How far one end goes without holding a frame that was not held before.
  const reach = (it: TimelineItem, side: Side, d: number) => {
    const plan = planTrim(it, side, d, fps)
    const by = plan.duration - it.duration
    return side === 'end' ? by - Math.max(0, plan.freeze - held(it)) : -by
  }
  let moved = reach(out, 'end', dt)
  if ((into as VisualItem).until) {
    // It makes up for it, down to half a second.
    moved = Math.min(moved, Math.max(0, Math.floor((into.duration - 0.5) * fps + EPS) / fps))
    return { moved, out: planTrim(out, 'end', moved, fps), into: null }
  }
  const start = reach(into, 'start', moved)
  if (moved < 0 && start > moved + 1e-6) {
    // It is used from its first frame on: it makes up for it at its end, so that the next cut stays.
    moved = 0 - reach(into, 'end', -moved)
    return { moved, out: planTrim(out, 'end', moved, fps), into: planTrim(into, 'end', -moved, fps) }
  }
  moved = start
  return { moved, out: planTrim(out, 'end', moved, fps), into: planTrim(into, 'start', moved, fps) }
}

/** A picture on top of the shots. */
export const isLayer = (item: TimelineItem | null | undefined): item is VisualItem & { track: 'V2' } => item?.track === 'V2'

/** Whether a picture on top was put over the whole frame. */
export const isWholeFrame = (item: TimelineItem | null | undefined) => {
  const place = item?.ov?.place as unknown
  return !!place && typeof place === 'object' && 'full' in place
}

/** Where what is seen of a picture on top is, in output pixels; it may reach past the frame. */
export const layerRect = (item: VisualItem): Rect | null => item.box || item.area || null

/** Sounds, words and pictures on top: what can be pulled at either end. */
export function canPull(item: TimelineItem): boolean {
  return item.kind === 'audio' || item.kind === 'text' || item.kind === 'graphic' || isLayer(item)
}
/** And slid along the video. Captions put in by hand are where their voice is. */
export const canSlide = (item: TimelineItem) => canPull(item) && !(isCaptions(item) && item.added)

/** Words shown as a voice says them. */
export const isCaptions = (item: TimelineItem | null | undefined): item is GraphicItem => item?.kind === 'graphic' && item.element.type === 'captions'

export interface SlidePlan { start: number; duration: number; edits: Override; changed: boolean }

/** Words or a picture on top moved by `din` at their start and `dout` at their end, within the video. */
function planText(item: TimelineItem, din: number, dout: number, fps: number, duration: number): SlidePlan {
  const end = item.start + item.duration
  const start = snapToFrame(clamp(item.start + din, 0, Math.max(0, duration - MIN_LENGTH)), fps)
  const until = snapToFrame(clamp(end + dout, start + MIN_LENGTH, Math.max(duration, start + MIN_LENGTH)), fps)
  const ov = item.ov || {}
  const edits: Override = {}
  // Those of a picture are the part of its clip that plays.
  const [from, to] = isLayer(item) ? ['from_delta', 'to_delta'] as const : ['in_delta', 'out_delta'] as const
  if (Math.abs(start - item.start) > 1e-4) edits[from] = r6((Number(ov[from]) || 0) + start - item.start)
  if (Math.abs(until - end) > 1e-4) edits[to] = r6((Number(ov[to]) || 0) + until - end)
  return { start, duration: r6(until - start), edits, changed: Object.keys(edits).length > 0 }
}

/** Moving one end of words by `dt` seconds. */
export function planTextTrim(item: TimelineItem, side: Side, dt: number, fps: number, duration: number): SlidePlan {
  return side === 'start'
    ? planText(item, Math.min(dt, item.duration - MIN_LENGTH), 0, fps, duration)
    : planText(item, 0, dt, fps, duration)
}

/** Sliding a sound or words by `dt` seconds. */
export function planSlide(item: TimelineItem, dt: number, fps: number, duration = Infinity): SlidePlan {
  if (item.kind === 'text' || item.kind === 'graphic' || isLayer(item)) {
    const d = clamp(dt, -item.start, Math.max(0, duration - item.start - item.duration))
    return planText(item, d, d, fps, duration)
  }
  const start = Math.max(0, snapToFrame(item.start + dt, fps))
  return {
    start, duration: item.duration, changed: Math.abs(start - item.start) > 0.5 / (fps || 24),
    edits: { shift: r6((Number(item.ov?.shift) || 0) + start - item.start) },
  }
}

/** Moving one end of a sound by `dt` seconds: the rest of it stays where it is on the timeline. */
export function planSoundTrim(item: AudioItem, side: Side, dt: number, fps: number): SlidePlan {
  const trims = ownSoundTrims(item)
  // A sound cut off by the end of the video: its end is where it is heard to end.
  const out = Number((item.base as { src_out?: number } | null | undefined)?.src_out)
  if (Number.isFinite(out) && trims.out + out > item.src_out + 0.05) trims.out = item.src_out - out
  const min = Math.min(item.duration, MIN_LENGTH)
  const snap = (v: number) => snapToFrame(v, fps)
  if (side === 'end') {
    const room = item.media_duration != null ? Math.max(0, item.media_duration - item.src_out) : 3600
    const d = clamp(snap(dt), min - item.duration, room)
    return { start: item.start, duration: item.duration + d, changed: Math.abs(d) > 0.5 / fps, edits: { out_delta: r6(trims.out + d), trim_take: item.take } }
  }
  const d = clamp(snap(dt), -Math.min(item.src_in, item.start), item.duration - min)
  return { start: item.start + d, duration: item.duration - d, changed: Math.abs(d) > 0.5 / fps, edits: { in_delta: r6(trims.in + d), trim_take: item.take } }
}

export function ownSoundTrims(item: AudioItem) {
  const ov = item.ov || {}
  const other = ov.trim_take && ov.trim_take !== item.take
  return { in: other ? 0 : Number(ov.in_delta) || 0, out: other ? 0 : Number(ov.out_delta) || 0 }
}

/** Playing another part of the same recording, `ds` seconds of it later, for as long and in the same place. */
export function planSlip(item: VisualItem | AudioItem, ds: number, fps: number): { srcIn: number; srcOut: number; changed: boolean; edits: Override } {
  const max = item.media_duration ?? item.src_out
  const d = r6(clamp(snapToFrame(ds, fps), -item.src_in, Math.max(-item.src_in, max - item.src_out)))
  const own = item.kind === 'audio' ? ownSoundTrims(item) : { in: ownTrims(item).inDelta, out: ownTrims(item).outDelta }
  const edits: Override = { in_delta: r6(own.in + d), out_delta: r6(own.out + d), trim_take: item.take }
  // A sound's start is where its recording starts: it goes back by as much as the part went on.
  if (item.kind === 'audio') edits.shift = r6((Number(item.ov?.shift) || 0) - d)
  return { srcIn: r6(item.src_in + d), srcOut: r6(item.src_out + d), changed: Math.abs(d) > 0.5 / fps, edits }
}

/** How far (timeline seconds) an edge may move: [earliest, latest]. */
export function trimLimits(item: TimelineItem, side: Side, fps = 24): [number, number] {
  const lo = planTrim(item, side, -1e6, fps)
  const hi = planTrim(item, side, 1e6, fps)
  return side === 'end'
    ? [lo.duration - item.duration, hi.duration - item.duration]
    : [item.duration - lo.duration, item.duration - hi.duration]
}

/** How long an item can be shown before a clip runs out and its last frame is held. */
export function clipRoom(item: TimelineItem): number {
  if (item.kind !== 'clip' || item.hold || item.media_duration == null) return Infinity
  return (item.media_duration - item.src_in) / (item.speed || 1)
}

export const swapLabel = (item: TimelineItem) => `Swap in another ${item.kind === 'audio' ? 'sound' : item.kind === 'still' ? 'picture' : 'clip'}…`

/** Several parts by one name: "5 shots", "2 captions". */
export function manyLabel(items: readonly TimelineItem[]): string {
  const kind = items.every(isCaptions) ? 'captions' : items.every(i => i.kind === 'graphic') ? 'graphics' : items.every(i => i.kind === 'text') ? 'texts' : items.every(i => i.kind === 'audio') ? 'sounds'
    : items.every(isLayer) ? 'pictures' : items.some(isOnPicture) ? 'items' : 'shots'
  return `${items.length} ${kind}`
}

/** What has a place of its own on the picture: words, graphics and pictures on top. */
export const isOnPicture = (item: TimelineItem) => item.kind === 'text' || item.kind === 'graphic' || isLayer(item)

/** What is taken hold of as one on the picture, by its ids: every part there is of its template, or it alone. */
export function thingOf(doc: Timeline | null | undefined, item: TimelineItem): string[] {
  const of = item.template?.id
  return of ? allItems(doc).filter(i => i.template?.id === of).map(i => i.id) : [item.id]
}

/** The template these are, all of it and nothing else; null for anything else. */
export function wholeTemplate(doc: Timeline | null | undefined, items: readonly TimelineItem[]) {
  const of = items[0]?.template
  return of && items.length > 1 && items.every(i => i.template?.id === of.id) && thingOf(doc, items[0]).length === items.length ? of : null
}

/** The hand edits that make a main-track item `want` seconds long. */
export function lengthEdit(item: TimelineItem, want: number, fps = 24): Override {
  return planTrim(item, 'end', Math.max(MIN_LENGTH, want) - item.duration, fps).edits
}

/**
 * The hand edits that play a clip at another speed. One trimmed by hand whose
 * end is at a set time stays as long as it was trimmed to: a trim is kept in
 * seconds of the clip, so it is written anew for the new speed.
 */
export function speedEdit(item: VisualItem, speed: number): Override {
  const { inDelta, outDelta } = ownTrims(item)
  if (!item.until || inDelta === outDelta) return { speed }
  return { speed, out_delta: r6(inDelta + (outDelta - inDelta) * (speed / (item.speed || 1))), trim_take: item.take }
}

// ---- adjusted and moving pictures --------------------------------------------------------

/** How much a movement goes by itself, as the server has it. */
export const MOVE_AMOUNT = 0.15

/** The CSS filters that adjust a picture as the saved file's are (see `_adjust_fx`); warmth is `warm(gain of red, gain of blue)`. */
export function adjustFilter(adjust: Adjust | null | undefined, warm: (red: number, blue: number) => string): string {
  const { brightness: b = 0, contrast: c = 0, saturation: s = 0, warmth: w = 0 } = adjust || {}
  return [
    b && `brightness(${r6(1 + b / 2)})`, c && `contrast(${r6(1 + c / 2)})`, s && `saturate(${r6(1 + s)})`,
    w && warm(r6(1 + 0.15 * w), r6(1 - 0.15 * w)),
  ].filter(Boolean).join(' ')
}

/** Where a moving shot looks `p` of the way through it: how far in, and the view's left and top edge in the picture. */
export function movedView(move: Move, p: number): { zoom: number; x: number; y: number } {
  const [a, b] = move.span || [0, 1]
  const at = a + (b - a) * clamp(p, 0, 1)
  const far = move.amount ?? MOVE_AMOUNT
  const zoom = move.kind === 'in' ? 1 + far * at : move.kind === 'out' ? 1 + far * (1 - at) : 1 + far
  const rest = 1 - 1 / zoom
  return { zoom, x: rest * (move.kind === 'left' ? 1 - at : move.kind === 'right' ? at : 0.5), y: rest * 0.5 }
}

// ---- reordering ----------------------------------------------------------------------

/** `ids` with `id` taken out and put back at `index` (an index into the rest). */
export function moveTo(ids: readonly string[], id: string, index: number): string[] {
  const rest = ids.filter(x => x !== id)
  const i = clamp(Math.round(index), 0, rest.length)
  return [...rest.slice(0, i), id, ...rest.slice(i)]
}

/** The order with `group`, kept together in its own order, put in at `index` among the others. */
export function moveManyTo(ids: readonly string[], group: readonly string[], index: number): string[] {
  const rest = ids.filter(x => !group.includes(x))
  const i = clamp(Math.round(index), 0, rest.length)
  return [...rest.slice(0, i), ...ids.filter(x => group.includes(x)), ...rest.slice(i)]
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

/** The size with this shape that keeps the short side of a `w` × `h` video, in even pixels. */
export function shapeSize(w: number, h: number, ratio: number): [number, number] {
  const short = Math.min(w, h)
  const even = (v: number) => Math.round(v / 2) * 2
  return ratio >= 1 ? [even(short * ratio), even(short)] : [even(short), even(short / ratio)]
}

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
  { name: 'opacity', label: 'Opacity', keys: ['opacity'] },
  { name: 'time', label: 'Time on screen', keys: ['from_delta', 'to_delta'] },
  { name: 'move', label: 'Movement', keys: ['move'] },
  { name: 'color', label: 'Color', keys: ['adjust'] },
  { name: 'transition', label: 'Transition', keys: ['transition'] },
  { name: 'text', label: 'Words', keys: ['text'] },
  { name: 'look', label: 'Look', keys: ['look', 'color', 'font', 'style', 'align'] },
  { name: 'motion', label: 'Motion', keys: ['motion'] },
  { name: 'size', label: 'Size', keys: ['size'] },
  { name: 'position', label: 'Place', keys: ['position', 'place'] },
  { name: 'fade', label: 'Fade', keys: ['fade', 'fade_in', 'fade_out'] },
  { name: 'volume', label: 'Volume', keys: ['gain_db', 'volume_db'] },
  { name: 'mute', label: 'Muted', keys: ['mute'] },
  { name: 'duck', label: 'Lower under speech', keys: ['duck'] },
  { name: 'moved', label: 'Place in time', keys: ['shift'] },
]

// Trims made on another take do nothing while this one shows.
const TRIM_KEYS = new Set<string>(['in_delta', 'out_delta', 'freeze'])
// A zero trim or hold is no change at all.
const ZERO_IS_NONE = new Set<string>(['in_delta', 'out_delta', 'freeze', 'dur_delta', 'shift'])

/** The hand changes applied to an item, grouped as the person thinks of them. */
export function itemChanges(item: TimelineItem): ChangeGroup[] {
  const ov = (item.ov || {}) as Record<string, unknown>
  const otherTake = 'take' in item && typeof ov.trim_take === 'string' && ov.trim_take !== item.take
  const present = new Set<string>(Object.entries(ov).filter(([k, v]) => {
    if (v == null) return false
    if (ZERO_IS_NONE.has(k) && Number(v) === 0) return false
    if (otherTake && TRIM_KEYS.has(k) && (k === 'freeze' || !item.edited?.includes('out_delta'))) return false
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

/** Seconds into words before they are all there: past their fade and their way in. */
export function textLead(it: TextItem | GraphicItem): number {
  const enter = it.motion?.enter
  return Math.max(it.fade_in || 0, enter ? (enter.dur || 0) + (enter.delay || 0) : 0)
}

/** The value in effect for one stored path of the edits, as the timeline shows it (null: the program's). */
export function valueInEffect(doc: Timeline | null | undefined, p: EditPath): unknown {
  if (!doc) return null
  if (p[0] === 'o') {
    // Something removed (and saved that way) is not on any track: it is in `removed`.
    if (p[2] === 'hidden' && (doc.removed || []).some(r => r.id === p[1])) return true
    const it = allItems(doc).find(i => i.id === p[1])
    const v = (it?.ov as Record<string, unknown> | undefined)?.[p[2]]
    return v === undefined ? null : v
  }
  if (p[0] === 't') return doc.slots?.[p[1]]?.chosen ?? null
  if (p[0] === 'p' && p[1] === END_FADE) return doc.end_fade || null
  if (p[0] === 'p' && p[1] === SHAPE) return doc.shape && (doc.shape[0] !== doc.width || doc.shape[1] !== doc.height) ? [doc.width, doc.height] : null
  if (p[0] === 'p') return doc.params.find(x => x.name === p[1])?.value ?? null
  if (p[0] === 'added') {
    // Captions that were saved can be given to another voice, and back.
    const it = allItems(doc).find(i => i.id === p[1])
    return isCaptions(it) && it.added ? { kind: 'captions', voice: it.voice } : null
  }
  if (p[0] === 'clips') return null
  return doc.order?.hand ? rowsOf(doc).main.map(m => m.id) : null
}
