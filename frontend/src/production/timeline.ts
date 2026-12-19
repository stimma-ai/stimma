// Pure time math over a timeline document: formatting, lookups, trims and
// gains. No DOM, no Vue, so it runs under the plain node test runner.
import type { AudioItem, CardItem, OverrideKey, Timeline, TimelineItem, Transition, VisualItem } from './types'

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

// ---- trims ---------------------------------------------------------------------------

export type Side = 'start' | 'end'

/** How far (timeline seconds) an edge may move: [earliest, latest]. */
export function trimLimits(item: TimelineItem, side: Side): [number, number] {
  const shrink = Math.max(0, item.duration - MIN_LENGTH)
  if (isFixedLength(item) || item.kind !== 'clip') {
    // Nothing behind a still or a card runs out; an hour is plenty of room.
    return side === 'end' ? [-shrink, 3600] : [-3600, shrink]
  }
  const speed = item.speed || 1
  if (side === 'end') {
    const more = item.media_duration != null ? Math.max(0, (item.media_duration - item.src_out) / speed) : 3600
    return [-shrink, more]
  }
  return [-Math.max(0, item.src_in / speed), shrink]
}

const round4 = (v: number) => Math.round(v * 10000) / 10000

/**
 * The hand edit that moves one edge by `dt` timeline seconds (positive is
 * later). A clip's ends move its source window; anything else changes its length.
 */
export function trimEdit(item: TimelineItem, side: Side, dt: number): { key: OverrideKey; value: number } {
  const [lo, hi] = trimLimits(item, side)
  const d = clamp(dt, lo, hi)
  const ov = item.ov || {}
  if (isFixedLength(item) || item.kind !== 'clip') {
    return { key: 'dur_delta', value: round4((ov.dur_delta || 0) + (side === 'end' ? d : -d)) }
  }
  const speed = item.speed || 1
  if (side === 'end') return { key: 'out_delta', value: round4((ov.out_delta || 0) + d * speed) }
  return { key: 'in_delta', value: round4((ov.in_delta || 0) + d * speed) }
}

/** Where an item would sit while its edge is dragged `dt`: the ghost. */
export function trimGhost(item: TimelineItem, side: Side, dt: number) {
  const [lo, hi] = trimLimits(item, side)
  const d = clamp(dt, lo, hi)
  return side === 'end'
    ? { start: item.start, duration: item.duration + d }
    : { start: item.start + d, duration: item.duration - d }
}

/** The hand edit that makes a main-track item `want` seconds long. */
export function lengthEdit(item: TimelineItem, want: number) {
  return trimEdit(item, 'end', Math.max(MIN_LENGTH, want) - item.duration)
}

// ---- the strip -----------------------------------------------------------------------

/** Ruler spacing in seconds for a given zoom: labels at least ~56px apart. */
export function rulerStep(pps: number): number {
  for (const step of [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300]) if (step * pps >= 56) return step
  return 600
}

// ---- hand changes on one item ---------------------------------------------------------

const CHANGE_GROUPS: Array<{ name: string; label: string; keys: OverrideKey[] }> = [
  { name: 'trim', label: 'Trim', keys: ['in_delta', 'out_delta'] },
  { name: 'length', label: 'Length', keys: ['dur_delta'] },
  { name: 'crop', label: 'Crop', keys: ['crop'] },
  { name: 'transition', label: 'Transition', keys: ['transition'] },
  { name: 'text', label: 'Words', keys: ['text'] },
  { name: 'volume', label: 'Volume', keys: ['gain_db', 'volume_db'] },
  { name: 'mute', label: 'Muted', keys: ['mute'] },
]

/** The hand changes applied to an item, grouped as the person thinks of them. */
export function itemChanges(item: TimelineItem): Array<{ name: string; label: string; keys: OverrideKey[] }> {
  const ov = item.ov || {}
  const present = new Set<string>(Object.entries(ov).filter(([, v]) => v != null).map(([k]) => k))
  return CHANGE_GROUPS
    .map(g => ({ ...g, keys: g.keys.filter(k => present.has(k)) }))
    .filter(g => g.keys.length > 0)
}

export function isEdited(item: TimelineItem): boolean {
  return itemChanges(item).length > 0 || (item.edited?.length ?? 0) > 0
}
