// What the person adds to a video: clips and pictures behind a shot, words
// over one, a sound at a time, a copy of a shot, and the cut that makes two
// shots of one. Each is a hand edit like the others: plain data over the
// program, so it can be undone, moved, trimmed and saved the same way.
import { setAdded, setOverride } from './edits.ts'
import { MIN_LENGTH, frameFloor, itemLabel, rowsOf } from './timeline.ts'
import type { AddedItem, CardItem, Edits, Override, Rect, Timeline, TimelineItem, VisualItem } from './types'

const r6 = (v: number) => Math.round(v * 1e6) / 1e6

/** A name for a new item that nothing in the video has, now or taken out. */
export function newId(stem: string, random: () => number = Math.random): string {
  return `${stem}-${Math.floor(random() * 36 ** 5).toString(36).padStart(5, '0')}`
}

export type Change = (e: Edits) => Edits

const isWhole = (r: Rect | null | undefined, w = 1, h = 1) => !r || (Math.abs(r.x) < 1e-6 && Math.abs(r.y) < 1e-6 && Math.abs(r.w - w) < 1e-4 && Math.abs(r.h - h) < 1e-4)

/** The same shot again as an added item, playing `[from, to]` of its take for `dur` seconds, with its hand edits on top. */
function sameShot(doc: Timeline, item: VisualItem | CardItem, from: number, to: number, dur: number): { spec: AddedItem; ov: Override } {
  if (item.kind === 'card') return { spec: { kind: 'card', label: itemLabel(item), color: item.color, dur: r6(dur) }, ov: {} }
  const spec: AddedItem = { kind: 'shot', slot: item.slot }
  // "Shot 3" is only its place: the new one gets its own.
  if (!/^Shot \d+$/.test(itemLabel(item))) spec.label = itemLabel(item)
  if (item.kind === 'clip') spec.src = [r6(from), r6(to)]
  if (item.hold && item.kind === 'clip') spec.hold = true
  if (item.kind === 'still' || item.hold || Math.abs((item.speed || 1) - 1) > 1e-6) spec.dur = r6(dur)
  if (!isWhole(item.source_crop)) spec.crop = item.source_crop!
  if (!isWhole(item.area, doc.width, doc.height)) spec.box = item.area!
  if (item.frame?.mode === 'fit') spec.fit = 'fit'
  if (item.volume_db) spec.volume_db = item.volume_db
  if (item.mute) spec.mute = true
  const f = item.frame || {}
  return { spec, ov: (f.zoom || 1) !== 1 || f.x || f.y ? { frame: { ...f } } : {} }
}

function withItem(e: Edits, id: string, spec: AddedItem, ov: Override = {}): Edits {
  let next = setAdded(e, 'added', id, spec)
  for (const [key, value] of Object.entries(ov)) next = setOverride(next, id, key as keyof Override, value as any)
  return next
}

/** The time a shot would be cut at for the playhead at `t`; null when that leaves too little on either side. */
export function splitTime(doc: Timeline | null | undefined, item: TimelineItem | null | undefined, t: number): number | null {
  if (!doc || !item || !rowsOf(doc).main.some(m => m.id === item.id)) return null
  const at = frameFloor(t, doc.fps)
  const min = Math.min(MIN_LENGTH, 0.2)
  const playing = item.duration - (item.kind === 'clip' ? Number(item.freeze) || 0 : 0)
  return at - item.start >= min - 1e-6 && item.start + playing - at >= min - 1e-6 ? at : null
}

/** Cut a main-track item in two at `at`: it ends there, and a new one plays the rest. */
export function split(doc: Timeline, item: VisualItem | CardItem, at: number): { id: string; change: Change } {
  const id = newId(item.id.replace(/-[a-z0-9]{5}$/, ''))
  const before = at - item.start
  const rest = r6(item.duration - before)
  const ov = item.ov || {}
  if (item.kind !== 'clip' || item.hold) {
    const { spec, ov: extra } = sameShot(doc, item, item.kind === 'clip' ? item.src_in : 0, item.kind === 'clip' ? item.src_in : 0, rest)
    return {
      id,
      change: e => withItem(setOverride(e, item.id, 'dur_delta', r6((Number(ov.dur_delta) || 0) - rest)), id, { ...spec, after: item.id, piece_of: item.id }, extra),
    }
  }
  const speed = item.speed || 1
  const freeze = Number(item.freeze) || 0
  const cut = r6(item.src_in + before * speed)
  const { spec, ov: extra } = sameShot(doc, item, cut, item.src_out, rest - freeze)
  if (freeze) { extra.freeze = freeze; extra.trim_take = item.take }
  const mine = !ov.trim_take || ov.trim_take === item.take
  return {
    id,
    change: e => {
      // From another take, only the length carried over: its end is an offset from this take's own.
      const end = mine ? (Number(ov.out_delta) || 0) + cut - item.src_out : cut - Number((item.base as { src_out?: number } | null)?.src_out ?? item.src_out)
      let next = setOverride(e, item.id, 'out_delta', r6(end))
      next = setOverride(next, item.id, 'trim_take', item.take)
      if (!mine) next = setOverride(next, item.id, 'in_delta', 0)
      if (freeze) next = setOverride(next, item.id, 'freeze', 0)
      return withItem(next, id, { ...spec, after: item.id, piece_of: item.id }, extra)
    },
  }
}

/** The cuts of a take (seconds of it) that fall inside what a clip item plays of it. */
export function cutsInside(item: TimelineItem | null | undefined, cuts: readonly number[]): number[] {
  if (!item || item.kind !== 'clip' || item.hold) return []
  const room = MIN_LENGTH * (item.speed || 1)
  return cuts.filter(c => c - item.src_in >= room && item.src_out - c >= room)
}

/** Take a clip that has several shots in it apart, at its cuts: one item for each. */
export function splitAtCuts(doc: Timeline, item: VisualItem, cuts: readonly number[]): Change {
  const at = cutsInside(item, cuts)
  if (!at.length) return e => e
  const first = split(doc, item, item.start + (at[0] - item.src_in) / (item.speed || 1))
  const stem = item.id.replace(/-[a-z0-9]{5}$/, '')
  const freeze = Number(item.freeze) || 0
  return e => {
    let next = first.change(e)
    // The cut falls where the clip has it, not on this video's nearest frame.
    let id = first.id
    let after = item.id
    const last = next.overrides[first.id]
    for (let i = 0; i < at.length; i++) {
      const to = at[i + 1] ?? item.src_out
      const { spec, ov } = sameShot(doc, item, at[i], to, (to - at[i]) / (item.speed || 1))
      const held = i === at.length - 1 && freeze ? { freeze, trim_take: item.take } : {}
      if (i === 0 && last) next = { ...next, overrides: Object.fromEntries(Object.entries(next.overrides).filter(([k]) => k !== first.id)) }
      next = withItem(next, id, { ...spec, after, piece_of: after }, { ...ov, ...held })
      after = id
      id = newId(stem)
    }
    return next
  }
}

/** The shot again, right behind itself. */
export function duplicate(doc: Timeline, item: VisualItem | CardItem): { id: string; change: Change } {
  const id = newId(item.id.replace(/-[a-z0-9]{5}$/, ''))
  const clip = item.kind === 'clip'
  const freeze = clip ? Number((item as VisualItem).freeze) || 0 : 0
  const { spec, ov } = sameShot(doc, item, clip ? item.src_in : 0, clip ? item.src_out : 0, item.duration - freeze)
  if (freeze) { ov.freeze = freeze; ov.trim_take = (item as VisualItem).take }
  return { id, change: e => withItem(e, id, { ...spec, after: item.id }, ov) }
}

/** Clips and pictures, in their order, behind `after` (null: at the start). */
export function addClips(mediaIds: readonly number[], after: string | null): { ids: string[]; change: Change } {
  const ids = mediaIds.map(() => newId('clip'))
  return {
    ids,
    change: e => mediaIds.reduce((next, mediaId, n) => setAdded(
      setAdded(next, 'added', ids[n], { kind: 'shot', slot: ids[n], after: n ? ids[n - 1] : after }),
      'clips', ids[n], [mediaId],
    ), e),
  }
}

export function addWords(over: string, style: 'title' | 'caption'): { id: string; change: Change } {
  const id = newId(style)
  return { id, change: e => setAdded(e, 'added', id, { kind: 'text', style, over, text: style === 'title' ? 'Title' : 'Caption' }) }
}

export function addSound(mediaId: number, at: number): { id: string; change: Change } {
  const id = newId('sound')
  return { id, change: e => setAdded(setAdded(e, 'added', id, { kind: 'audio', slot: id, at: r6(at), label: 'Sound' }), 'clips', id, [mediaId]) }
}

/** Another clip as a new take of the item's slot, picked at once. */
export function swapClip(doc: Timeline, slot: string, mediaId: number): Change {
  const takes = doc.slots?.[slot]?.takes || []
  const have = takes.find(t => t.media_id === mediaId)
  const id = have?.id || `t${Math.max(0, ...takes.map(t => Number(/^t(\d+)$/.exec(t.id)?.[1]) || 0)) + 1}`
  return e => {
    const next = { ...e, takes: { ...e.takes, [slot]: id } }
    return have ? next : setAdded(next, 'clips', slot, [...(e.clips?.[slot] || []), mediaId])
  }
}
