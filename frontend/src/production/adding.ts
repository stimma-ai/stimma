// What the person adds to a video: clips and pictures behind a shot, words
// over one, a sound at a time, a copy of a shot, and the cut that makes two
// shots of one. Each is a hand edit like the others: plain data over the
// program, so it can be undone, moved, trimmed and saved the same way.
import { setAdded, setOverride, undoOverride } from './edits.ts'
import { motionForCopy } from './dopeSheet.ts'
import { middleOf, settingsOf, type Effective } from './effective.ts'
import { MIN_LENGTH, allItems, frameFloor, isBed, isCaptions, isLayer, isSpoken, itemLabel, layerRect, rowsOf } from './timeline.ts'
import type { AddedItem, AudioItem, CardItem, Edits, GraphicItem, Override, Place, Rect, SoundPlace, TextItem, TextStyle, Timeline, TimelineItem, VisualItem } from './types'

/** Where the selected sound would be cut for the playhead at `t`; null too near an end. */
export function splitSoundTime(doc: Timeline | null | undefined, item: AudioItem, t: number): number | null {
  if (!doc) return null
  const at = frameFloor(t, doc.fps)
  return at - item.start >= LEAST - 1e-6 && item.start + item.duration - at >= LEAST - 1e-6 ? at : null
}

/** How far a sound goes down while somebody speaks, by hand or in the program; 0 when it doesn't. */
export function duckOf(item: AudioItem): number {
  if (item.ov?.duck != null) return item.ov.duck
  const least = Math.min(0, ...item.envelope.map(p => p.db))
  return least < -1 ? least : 0
}

/** What another piece or copy of a sound keeps of how it is heard. */
const levelOf = (item: AudioItem): Override => ({ ...(duckOf(item) ? { duck: duckOf(item) } : {}), ...(item.mute ? { mute: true } : {}) })

/** Cut a sound in two at `at`: it ends there, and a new one plays the rest from there on. */
export function splitSound(item: AudioItem, at: number): { id: string; change: Change } {
  const id = newId(item.id.replace(/-[a-z0-9]{5}$/, ''))
  const before = at - item.start
  const ov = item.ov || {}
  const mine = !ov.trim_take || ov.trim_take === item.take
  const base = item.base as { src_out?: number } | null | undefined
  const spec: AddedItem = {
    kind: 'audio', slot: item.slot, at: r6(at), src: [r6(item.src_in + before), r6(item.src_out)], label: itemLabel(item),
    // So that both go along when shots before them change, and the end of this one stays at the cut.
    piece_of: item.id, take: item.take, was_out: r6(item.src_out - (mine ? Number(ov.out_delta) || 0 : 0)),
    anchor: r6(item.start - item.src_in - (Number(ov.shift) || 0)),
  }
  if (item.gain_db) spec.gain_db = item.gain_db
  if (item.fade_out) spec.fade_out = item.fade_out
  return {
    id,
    change: e => {
      const cut = item.src_in + before
      let next = setOverride(e, item.id, 'out_delta', r6(mine ? (Number(ov.out_delta) || 0) + cut - item.src_out : cut - Number(base?.src_out ?? item.src_out)))
      next = setOverride(next, item.id, 'trim_take', item.take)
      if (item.fade_out) next = setOverride(next, item.id, 'fade_out', 0)
      return withItem(next, id, spec, levelOf(item))
    },
  }
}

/** The least a part is cut down to by a key. */
export const LEAST = 0.2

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
  if (!isWhole(item.area, doc.width, doc.height)) {
    // Written in the frame the video was made in, whatever shape and size it has now.
    const [kx, ky] = [(doc.shape?.[0] || doc.width) / doc.width, (doc.shape?.[1] || doc.height) / doc.height]
    const a = item.area!
    spec.box = { x: r6(a.x * kx), y: r6(a.y * ky), w: r6(a.w * kx), h: r6(a.h * ky) }
  }
  if (item.frame?.mode === 'fit') spec.fit = 'fit'
  if (item.volume_db) spec.volume_db = item.volume_db
  if (item.mute) spec.mute = true
  const f = item.frame || {}
  const ov: Override = (f.zoom || 1) !== 1 || f.x || f.y ? { frame: { ...f } } : {}
  if (item.adjust) ov.adjust = { ...item.adjust }
  if (item.move) ov.move = { ...item.move }
  return { spec, ov }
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
  // The shot goes on moving over its picture where the first piece left off.
  const move = item.kind !== 'card' && item.move
  const [m0, m1] = (move && move.span) || [0, 1]
  const mid = Math.round((m0 + (m1 - m0) * (before / item.duration)) * 1e4) / 1e4
  const first = (e: Edits) => (move ? setOverride(e, item.id, 'move', { ...move, span: [m0, mid] }) : e)
  const second = (made: Override): Override => (move ? { ...made, move: { ...move, span: [mid, m1] } } : made)
  if (item.kind !== 'clip' || item.hold) {
    const { spec, ov: extra } = sameShot(doc, item, item.kind === 'clip' ? item.src_in : 0, item.kind === 'clip' ? item.src_in : 0, rest)
    return {
      id,
      change: e => withItem(first(setOverride(e, item.id, 'dur_delta', r6((Number(ov.dur_delta) || 0) - rest))), id, { ...spec, after: item.id, piece_of: item.id }, second(extra)),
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
      return withItem(first(next), id, { ...spec, after: item.id, piece_of: item.id }, second(extra))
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
      if (item.move) {
        // Each goes on moving where the one before it left off.
        const [m0, m1] = item.move.span || [0, 1]
        const by = (t: number) => round4(m0 + (m1 - m0) * Math.min(1, (t - item.src_in) / ((item.speed || 1) * item.duration)))
        ov.move = { ...item.move, span: [by(at[i]), i === at.length - 1 ? m1 : by(to)] }
      }
      const held = i === at.length - 1 && freeze ? { freeze, trim_take: item.take } : {}
      if (i === 0 && last) next = { ...next, overrides: Object.fromEntries(Object.entries(next.overrides).filter(([k]) => k !== first.id)) }
      next = withItem(next, id, { ...spec, after, piece_of: after }, { ...ov, ...held })
      after = id
      id = newId(stem)
    }
    return next
  }
}

/**
 * The stretches of a clip between its pauses, in seconds of it, each with a little
 * air around it: `peaks` is its outline, `per` values a second. The same rule as the
 * server's for a voice.
 */
export function heardRanges(peaks: ArrayLike<number>, per: number, from: number, to: number): Array<[number, number]> {
  const a = Math.floor(from * per)
  const b = Math.min(peaks.length, Math.ceil(to * per))
  const part = Array.from({ length: Math.max(0, b - a) }, (_, i) => peaks[a + i])
  if (!part.length) return []
  const floor = [...part].sort((x, y) => x - y)[Math.floor(part.length / 10)]
  const line = Math.max(Math.max(...part) * 0.08, floor * 2, 0.012)
  const runs: Array<[number, number]> = []
  part.forEach((v, i) => {
    if (v < line) return
    const last = runs[runs.length - 1]
    if (last && i - last[1] <= 0.35 * per) last[1] = i + 1
    else runs.push([i, i + 1])
  })
  return runs.filter(([x, y]) => y - x >= 0.06 * per)
    .map(([x, y]) => [Math.max(from, (a + x) / per - 0.08), Math.min(to, (a + y) / per + 0.15)])
}

/** A shot without its pauses: it plays the first stretch, and a new piece behind it each of the others. */
export function withoutPauses(doc: Timeline, item: VisualItem, ranges: ReadonlyArray<readonly [number, number]>): Change {
  const [first, ...rest] = ranges
  if (!first) return e => e
  const ov = item.ov || {}
  const mine = !ov.trim_take || ov.trim_take === item.take
  const base = item.base as { src_in?: number; src_out?: number } | null
  const at = (now: number, key: 'in_delta' | 'out_delta', own: number | undefined, want: number) =>
    r6(mine ? (Number(ov[key]) || 0) + want - now : want - Number(own ?? now))
  const stem = item.id.replace(/-[a-z0-9]{5}$/, '')
  return e => {
    let next = setOverride(e, item.id, 'in_delta', at(item.src_in, 'in_delta', base?.src_in, first[0]))
    next = setOverride(next, item.id, 'out_delta', at(item.src_out, 'out_delta', base?.src_out, first[1]))
    next = setOverride(next, item.id, 'trim_take', item.take)
    if (Number(item.freeze)) next = setOverride(next, item.id, 'freeze', 0)
    let after = item.id
    for (const [from, to] of rest) {
      const id = newId(stem)
      const { spec, ov: extra } = sameShot(doc, item, from, to, (to - from) / (item.speed || 1))
      next = withItem(next, id, { ...spec, after, piece_of: after }, extra)
      after = id
    }
    return next
  }
}

/** The shot again, right behind itself. */
export function duplicate(doc: Timeline, item: VisualItem | CardItem, after: string | null = item.id): { id: string; change: Change } {
  const id = newId(item.id.replace(/-[a-z0-9]{5}$/, ''))
  const clip = item.kind === 'clip'
  const freeze = clip ? Number((item as VisualItem).freeze) || 0 : 0
  const { spec, ov } = sameShot(doc, item, clip ? item.src_in : 0, clip ? item.src_out : 0, item.duration - freeze)
  if (freeze) { ov.freeze = freeze; ov.trim_take = (item as VisualItem).take }
  return { id, change: e => withItem(e, id, { ...spec, after }, ov) }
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

/** Where a picture on top put in by hand starts out. */
export const NEW_PLACE: Place = { x: 0.79, y: 0.2, w: 0.34 }
/** A picture or clip on top of a shot, in the upper right corner. */
export function addLayer(mediaId: number, over: string): { id: string; change: Change } {
  const id = newId('top')
  return {
    id,
    change: e => withItem(setAdded(e, 'clips', id, [mediaId]), id, { kind: 'layer', slot: id, over, label: 'Picture-in-picture' }, { place: NEW_PLACE }),
  }
}

/** A picture on top put in by hand, shown over the whole video or over one shot only. */
export function layerThrough(item: VisualItem, through: boolean, shot: string | null): Change {
  const spec: AddedItem = { kind: 'layer', slot: item.slot, label: itemLabel(item), ...(through ? { through: true } : { over: shot || item.over?.[0] }) }
  return e => undoOverride(setAdded(e, 'added', item.id, spec), item.id, ['from_delta', 'to_delta'])
}

export const CORNERS = ['top-left', 'top-right', 'center', 'bottom-left', 'bottom-right'] as const
/** The place that puts a picture on top into a corner, a little off the edges, or in the middle. */
export function cornerPlace(doc: Timeline, item: VisualItem, where: typeof CORNERS[number]): Place {
  const r = layerRect(item) || { x: 0, y: 0, w: doc.width, h: doc.height }
  // Coming from the whole frame it gets small again.
  const full = r.w >= doc.width * 0.98 && r.h >= doc.height * 0.98
  const w = full ? doc.width * 0.34 : r.w
  const h = w * (full && item.media_width && item.media_height ? item.media_height / item.media_width : r.h / r.w)
  const off = 0.04 * Math.min(doc.width, doc.height)
  const x = where === 'center' ? 0.5 : where.endsWith('left') ? (off + w / 2) / doc.width : 1 - (off + w / 2) / doc.width
  const y = where === 'center' ? 0.5 : where.startsWith('top') ? (off + h / 2) / doc.height : 1 - (off + h / 2) / doc.height
  return { x: round4(x), y: round4(y), w: round4(w / doc.width) }
}
const round4 = (v: number) => Math.round(v * 1e4) / 1e4

/** The size new words start at, in output pixels, as the server counts it: against the short side once the shape was changed. */
function textBase(doc: Timeline): number {
  const [w, h] = doc.shape || [doc.width, doc.height]
  return Math.max(8, Math.round(0.085 * h)) * (Math.min(doc.width, doc.height) / Math.min(w, h))
}
const UNSET = { size: 1, place: null, style: null }
/** Where words were put, by the program or by hand; null for the usual place of their kind. */
const placeOf = (t: TextItem) => t.placed ?? null
const samePlace = (a: [number, number] | null, b: [number, number] | null) => (!a || !b ? a === b : Math.abs(a[0] - b[0]) < 0.004 && Math.abs(a[1] - b[1]) < 0.004)

/** What makes words drawn at `basePx` look like `like`: only what differs from `now`. */
function lookOf(like: TextItem, basePx: number, now: { size: number; place: [number, number] | null; style?: TextStyle | null }): Override {
  const ov: Override = {}
  // The whole style, which says everything their look, color and font do.
  if (like.look_style && JSON.stringify(like.look_style) !== JSON.stringify(now.style ?? null)) {
    ov.look = like.look || 'plain'
    ov.style = like.look_style
  }
  const size = like.font_size && basePx ? Math.round((like.font_size / basePx) * 100) / 100 : now.size
  if (Math.abs(size - now.size) > 0.02) ov.size = size
  if (!samePlace(placeOf(like), now.place)) ov.position = placeOf(like)
  return ov
}

/** The other words of the same kind in the video that look unlike these. */
export function unlikeTexts(doc: Timeline | null | undefined, like: TextItem): TextItem[] {
  // Words on a card are its title, not a caption of what is seen.
  const cards = new Set(rowsOf(doc).main.filter(m => m.kind === 'card').map(m => m.id))
  const shown = new Set(rowsOf(doc).main.map(m => m.id))
  const over = (t: TextItem) => (t.over || []).filter(id => shown.has(id))
  const under = (t: TextItem) => (over(t).length ? over(t) : [rowsOf(doc).main.filter(m => m.start <= t.start + 1e-6).pop()?.id || ''])
  const onCard = (t: TextItem) => under(t).every(id => cards.has(id))
  return (rowsOf(doc).text as TextItem[]).filter(t => t.id !== like.id && onCard(t) === onCard(like) && (t.style || 'caption') === (like.style || 'caption') && Object.keys(toLook(t, like)).length > 0)
}
function toLook(t: TextItem, like: TextItem): Override {
  const size = t.size || 1
  const ov = lookOf(like, (t.font_size || 0) / size, { size, place: placeOf(t), style: t.look_style })
  if (!samePlace(madeAt(t), madeAt(like))) { delete ov.size; delete ov.position }
  return ov
}
/** Where the program put words: a step's number in the corner stays there, and its size, when the captions change. */
const madeAt = (t: TextItem) => (t.base as { position?: [number, number] | null } | null | undefined)?.position ?? null

/** Every other text of the same kind drawn like this one: look, font and color, and size and place for those made for the same place. */
export function matchTexts(doc: Timeline, like: TextItem): Change {
  const others = unlikeTexts(doc, like).map(t => [t.id, toLook(t, like)] as const)
  return e => others.reduce((next, [id, ov]) => Object.entries(ov).reduce(
    (n, [key, value]) => setOverride(n, id, key as keyof Override, value as any), next), e)
}

/** Words over a shot, drawn like the last ones of their kind before it. */
export function addWords(doc: Timeline, over: string): { id: string; change: Change } {
  const id = newId('title')
  const at = rowsOf(doc).main.find(m => m.id === over)?.start ?? 0
  const kin = (rowsOf(doc).text as TextItem[]).filter(t => t.style === 'title')
  const like = kin.filter(t => t.start <= at + 1e-6).pop() || kin[0]
  const ov = like ? lookOf(like, textBase(doc), UNSET) : {}
  return { id, change: e => withItem(e, id, { kind: 'text', style: 'title', over, text: 'Text' }, ov) }
}

/** A graphic over a shot, with the settings it starts out with. */
export function addGraphic(over: string, type: string, settings: Record<string, unknown>, label?: string): { id: string; change: Change } {
  const id = newId(type.replace('_', '-'))
  return { id, change: e => withItem(e, id, { kind: 'graphic', type, settings, over, ...(label ? { label } : {}) }) }
}

/** A template made of parts over a shot; the id of the part to pick first. */
export function addTemplate(over: string, name: string, params: Record<string, unknown>, first: string): { id: string; change: Change } {
  const id = newId(name.replace('_', '-'))
  return { id: `${id}-${first}`, change: e => withItem(e, id, { kind: 'template', name, params, over } as AddedItem) }
}

/** Every part of template `id`, shown or removed. */
export function templateParts(doc: Timeline | null | undefined, id: string): string[] {
  const of = (i: { id: string; template?: { id: string } | null }) => i.template?.id === id
  return [...new Set([...allItems(doc).filter(of).map(i => i.id), ...(doc?.removed || []).filter(of).map(r => r.id)])]
}

/** Take a whole template out (every part), as one change. */
export function removeTemplate(doc: Timeline | null | undefined, id: string): Change {
  const parts = templateParts(doc, id)
  return e => parts.reduce((next, part) => setOverride(next, part, 'hidden', true), e)
}

/** Put every removed part of a template back, as one change. */
export function restoreTemplate(doc: Timeline | null | undefined, id: string): Change {
  const parts = templateParts(doc, id)
  return e => parts.reduce((next, part) => undoOverride(next, part, ['hidden']), e)
}

/** Whether a part can be copied: captions belong to the voice they follow, and a picture on top is put in again. */
export const canDuplicate = (it: TimelineItem | null | undefined) => !!it && !isLayer(it) && !isCaptions(it)

/** A little down and to the right, or the other way where that leaves the picture: a copy over what it was made from is seen beside it. */
function beside([x, y]: readonly number[], doc: Timeline): [number, number] {
  const d = 0.05 * Math.min(doc.width, doc.height)
  const [dx, dy] = [d / doc.width, d / doc.height]
  return [r6(x + dx > 0.95 ? x - dx : x + dx), r6(y + dy > 0.95 ? y - dy : y + dy)]
}

/**
 * Words or a graphic again, as long as they are: over the next shot when all of it fits there, else at its
 * own time and a little beside it; or over `to`, which may be the copy of their own shot.
 */
export function duplicateOver(doc: Timeline, item: Effective, to?: { shot: string; twin?: boolean }): { id: string; change: Change } | null {
  const main = rowsOf(doc).main
  // Over a shot, words come and go in the middle of a dissolve: in whole frames, as the server counts them. In the oldest videos they stay all of it.
  const lap = (m: VisualItem | CardItem | undefined) => (m && (doc.rules ?? 2) >= 2 && (m.transition?.kind === 'dissolve' || m.transition?.kind === 'wipe') ? Math.round(m.transition.duration * doc.fps) : 0)
  const home = Math.max(0, main.findLastIndex(m => m.start + Math.floor(lap(m) / 2) / doc.fps <= item.start + 1e-6))
  // The copy of a shot joins on with a cut.
  const span = (i: number) => [main[i].start + (to?.twin ? 0 : Math.floor(lap(main[i]) / 2) / doc.fps), main[i].start + main[i].duration - (to?.twin ? 0 : Math.ceil(lap(main[i + 1]) / 2) / doc.fps)]
  const fits = !to && home + 1 < main.length && span(home + 1)[1] - span(home + 1)[0] >= item.duration - 1e-3
  const n = to && !to.twin ? main.findIndex(m => m.id === to.shot) : fits ? home + 1 : home
  const shot = main[n]
  if (!shot || !canDuplicate(item)) return null
  const [from, until] = span(n)
  const start = to?.twin || (!to && !fits) ? item.start : from
  const middle = item.placed || (item.kind === 'graphic' ? middleOf(item) : item.position)
  const place = !to && !fits && middle ? beside(middle, doc) : item.placed

  const base = (item.base || {}) as { size?: number; fade?: number | null }
  const motion = motionForCopy(item)
  const ov: Override = {
    // On a look just picked the program's settings are put aside, and only the hand's count.
    ...(item.restyled ? { look: item.look, ...(item.ov?.style ? { style: item.ov.style } : {}) } : item.look_style ? { look: item.look || 'plain', style: item.look_style } : {}),
    ...(item.size && item.size !== 1 ? { size: item.size } : {}),
    ...(place ? { position: place } : {}),
    ...(item.kind === 'text' && item.align ? { align: item.align as Override['align'] } : {}),
    ...(item.ov?.fade != null ? { fade: item.ov.fade } : {}),
    // An arrow that does not draw itself on says so: a new one would.
    ...(motion || item.kind === 'graphic' ? { motion: motion || { enter: null, exit: null, keys: {} } } : {}),
  }
  const [din, dout] = [r6(start - from), r6(start + item.duration - until)]
  if (Math.abs(din) > 1e-4) ov.in_delta = din
  if (Math.abs(dout) > 1e-4) ov.out_delta = dout
  const like = { over: to?.shot ?? shot.id, ...(base.fade != null ? { fade: base.fade } : {}) }
  if (item.kind === 'graphic') {
    const id = newId(item.element.type.replace('_', '-'))
    const { type, ...settings } = settingsOf(item)
    return { id, change: e => withItem(e, id, { kind: 'graphic', type, settings, label: itemLabel(item), ...like }, ov) }
  }
  const style = item.style === 'title' || item.style === 'label' ? item.style : 'caption'
  const id = newId(style)
  return { id, change: e => withItem(e, id, { kind: 'text', style, text: item.text, ...(base.size ? { size: base.size } : {}), ...like }, ov) }
}

/** The shots whose own sound is heard. */
export const heardShots = (doc: Timeline | null | undefined) =>
  rowsOf(doc).main.filter((m): m is VisualItem => m.kind === 'clip' && !!m.has_audio && !m.hold && !m.mute)

/** Bring the shots' own sound to one level: lower when music or a voice runs over it. `levels` is how loud each clip is by itself. */
export function evenSound(doc: Timeline, levels: Readonly<Record<string, number | null | undefined>>): { count: number; change: Change } {
  const want = rowsOf(doc).audio.length ? -26 : -20
  const next = heardShots(doc).flatMap(m => {
    const level = levels[m.media_id]
    if (level == null) return []
    const db = Math.round(Math.min(12, Math.max(-40, want - level)) * 2) / 2
    return Math.abs(db - (m.volume_db || 0)) < 0.5 ? [] : [[m.id, db] as const]
  })
  return { count: next.length, change: e => next.reduce((n, [id, db]) => setOverride(n, id, 'volume_db', db), e) }
}

/** The gain a new sound comes in with: `level` is how loud the recording is. */
export function settledGain(doc: Timeline | null | undefined, item: AudioItem, level: number): number {
  const others = rowsOf(doc).audio.filter(a => a.id !== item.id)
  // Long is music (or a bed of sound), short is an effect or a line.
  const want = (item.media_duration || 0) < 8 ? -16 : others.some(a => (a.media_duration || 0) < 20) ? -30 : -20
  return Math.round(Math.min(12, Math.max(-40, want - level)) * 2) / 2
}

/** Seconds one repeat of a sound runs into the next. */
const LAP = 0.8

/** How often a sound has to be played again to last to the end of the video; 0 when it does already. */
export function repeatsToEnd(doc: Timeline | null | undefined, item: TimelineItem | null | undefined): number {
  if (!doc || item?.kind !== 'audio' || item.duration < 3) return 0
  const left = doc.duration - item.start - item.duration
  return left < 1.5 ? 0 : Math.min(40, Math.ceil(left / (item.duration - LAP)))
}

/** The sound played again and again to the end of the video, each time faded over from the one before; the last fades out. */
export function repeatToEnd(doc: Timeline, item: AudioItem): Change {
  const n = repeatsToEnd(doc, item)
  const step = item.duration - LAP
  const kept = levelOf(item)
  return e => {
    let next = setOverride(e, item.id, 'fade_out', LAP)
    for (let i = 1; i <= n; i++) {
      const at = item.start + i * step
      const dur = Math.min(item.duration, doc.duration - at)
      if (dur < 0.2) break
      next = withItem(next, newId('sound'), {
        kind: 'audio', slot: item.slot, at: r6(at), src: [r6(item.src_in), r6(item.src_in + dur)], label: itemLabel(item),
        ...(item.gain_db ? { gain_db: item.gain_db } : {}), fade_in: LAP, fade_out: i === n ? Math.min(1.5, r6(dur / 2)) : LAP,
      }, kept)
    }
    return next
  }
}

/** The same stretch of sound again, right behind itself; at the start when nothing is left behind it. */
export function duplicateSound(doc: Timeline, item: AudioItem, place?: number): { id: string; change: Change } {
  const id = newId('sound')
  const end = item.start + item.duration
  const at = place ?? (end < doc.duration - 0.1 ? end : 0)
  const spec: AddedItem = { kind: 'audio', slot: item.slot, at: r6(at), src: [r6(item.src_in), r6(item.src_out)], label: itemLabel(item) }
  if (item.gain_db) spec.gain_db = item.gain_db
  if (item.fade_in) spec.fade_in = item.fade_in
  if (item.fade_out) spec.fade_out = item.fade_out
  const on = isBed(item) ? null : shotFor(doc, at, !isSpoken(item))
  return { id, change: e => withItem(e, id, spec, { ...levelOf(item), ...(on ? { on } : {}) }) }
}

export function addSound(mediaId: number, at: number): { id: string; change: Change } {
  const id = newId('sound')
  return { id, change: e => setAdded(setAdded(e, 'added', id, { kind: 'audio', slot: id, at: r6(at) }), 'clips', id, [mediaId]) }
}

/** The shot a line or an effect at `t` goes along with; of two in a dissolve, the one coming in. */
export function shotFor(doc: Timeline | null | undefined, t: number, tied = false): SoundPlace | null {
  const main = rowsOf(doc).main
  const home = main.filter(m => m.start <= t + 1e-6).pop() || main[0]
  return home ? { shot: home.id, offset: r6(t - home.start), ...(tied && home.kind === 'clip' ? { src: home.src_in, take: home.take } : {}) } : null
}
/** How far into its shot a sound is put now, before what it was moved by hand. */
function offsetNow(on: SoundPlace, shot: VisualItem | CardItem): number {
  return on.src != null && shot.kind === 'clip' && shot.take === on.take ? on.offset - (shot.src_in - on.src) / (shot.speed || 1) : on.offset
}

/** The sounds over the later piece of a shot that was split at `at` go along with that piece. */
export function soundsBehind(doc: Timeline, item: TimelineItem, piece: string, at: number): Change {
  const moved = rowsOf(doc).audio.filter(a => a.ov?.on?.shot === item.id && a.start >= at - 1e-6)
  const before = at - item.start
  return e => moved.reduce((next, a) => {
    const on = a.ov!.on!
    const clip = on.src != null && item.kind === 'clip' ? { src: r6(item.src_in + before * (item.speed || 1)), take: item.take } : {}
    return setOverride(next, a.id, 'on', { shot: piece, offset: r6(offsetNow(on, item as VisualItem) - before), ...clip })
  }, e)
}

/** Sounds the change moved by hand go along with the shot they are over now. */
export function rehomed(doc: Timeline | null | undefined, before: Edits, after: Edits): Edits {
  const rows = rowsOf(doc)
  let next = after
  for (const a of rows.audio) {
    const on = a.ov?.on
    const shift = after.overrides[a.id]?.shift
    if (!on || shift === before.overrides[a.id]?.shift) continue
    const was = rows.main.find(m => m.id === on.shot)
    const now = shotFor(doc, Math.max(0, a.start + (Number(shift) || 0) - (Number(a.ov?.shift) || 0)), on.src != null)
    if (!was || !now || now.shot === on.shot) continue
    const start = rows.main.find(m => m.id === now.shot)!.start
    next = setOverride(next, a.id, 'on', { ...now, offset: r6(offsetNow(on, was) + was.start - start) })
  }
  return next
}

/** A shot's own sound as a sound by itself, so that it can run on under the next shot, or come in before its picture. */
export function separateSound(doc: Timeline, item: VisualItem): { id: string; change: Change } | null {
  if (!canSeparate(item)) return null
  const id = newId('sound')
  const spec: AddedItem = { kind: 'audio', slot: item.slot, at: r6(item.start), src: [r6(item.src_in), r6(item.src_out)], label: `${itemLabel(item)} (sound)` }
  if (item.volume_db) spec.gain_db = item.volume_db
  // Its captions, when they were put in by hand, are of that sound from now on.
  const captions = captionsOf(doc).filter(c => c.added && c.voice === item.id)
  return { id, change: e => captions.reduce((next, c) => setAdded(next, 'added', c.id, { kind: 'captions', voice: id }),
    withItem(setOverride(e, item.id, 'mute', true), id, spec, { on: { shot: item.id, offset: 0, src: item.src_in, take: item.take } })) }
}
export const canSeparate = (item: TimelineItem | null | undefined): item is VisualItem =>
  item?.kind === 'clip' && !!item.has_audio && !item.mute && !item.hold && Math.abs((item.speed || 1) - 1) < 1e-3

/** What captions start out with (backend/productions/elements.py, program.py). */
const CAPTIONS = { group: 4, mode: 'highlight', accent: '#FFD84D' } as const
const CAPTIONS_AT = [0.5, 0.86]
const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null)
const captionsOf = (doc: Timeline | null | undefined) => rowsOf(doc).text.filter(isCaptions)
/** How captions look, where they are and how many words they show, whoever made them so. */
const captionLook = (it: GraphicItem) => ({
  // Those put in by hand can be above others for a while: that is not where they were put.
  look: it.look, style: it.look_style, size: it.size || 1, position: (it.placed || (it.added ? CAPTIONS_AT : it.element.at)) as [number, number],
  element: { group: it.element.group, mode: it.element.mode, accent: it.element.accent },
})

/** What a voice says shown as it is said, drawn like the last captions before it. Its words are the server's to find. */
export function captionLines(doc: Timeline, lines: readonly TimelineItem[]): { ids: string[]; change: Change } {
  const kin = captionsOf(doc)
  const made = lines.map(line => {
    const like = kin.filter(c => c.start <= line.start + 1e-6).pop() || kin[0]
    return { id: newId('captions'), voice: line.id, ov: like ? changedLook(like) : {} }
  })
  return { ids: made.map(m => m.id), change: e => made.reduce((next, m) => withItem(next, m.id, { kind: 'captions', voice: m.voice }, m.ov), e) }
}
/** Only what sets these apart from new ones. */
function changedLook(like: GraphicItem): Override {
  const { look, style, size, position, element } = captionLook(like)
  const set = Object.fromEntries(Object.entries(element).filter(([k, v]) => !same(v, CAPTIONS[k as keyof typeof CAPTIONS])))
  return {
    // The program can have given its own any style; those put in by hand say when theirs was changed.
    ...(look && style && (!like.added || like.ov?.look || like.ov?.style) ? { look, style } : {}),
    ...(size !== 1 ? { size } : {}),
    ...(same(position, CAPTIONS_AT) ? {} : { position }),
    ...(Object.keys(set).length ? { element: set } : {}),
  }
}

/** The other captions in the video that look unlike these. */
export const unlikeCaptions = (doc: Timeline | null | undefined, like: GraphicItem) =>
  captionsOf(doc).filter(c => c.id !== like.id && !same(captionLook(c), captionLook(like)))
/** All of them drawn like these, in the same place. */
export function matchCaptions(doc: Timeline, like: GraphicItem): Change {
  const { element, position, ...rest } = captionLook(like)
  return e => unlikeCaptions(doc, like).reduce((next, c) => {
    const to = setOverride(next, c.id, 'element', { ...(next.overrides[c.id]?.element ?? c.ov?.element ?? {}), ...element })
    // In the usual place they still make room for one another.
    const at = setOverride(to, c.id, 'position', c.added && same(position, CAPTIONS_AT) ? null : position)
    return Object.entries(rest).reduce((n, [key, value]) => setOverride(n, c.id, key as keyof Override, value as any), at)
  }, e)
}

/** Captions put in by hand go on over the later pieces of what they are for, when the change cut it. */
export function captionedPieces(doc: Timeline | null | undefined, before: Edits, after: Edits): Edits {
  let next = after
  for (const [id, spec] of Object.entries(after.added || {})) {
    if (!spec?.piece_of || before.added?.[id] || (spec.kind !== 'shot' && spec.kind !== 'audio')) continue
    let first = spec.piece_of
    while (after.added?.[first]?.piece_of && !before.added?.[first]) first = after.added[first]!.piece_of!
    const like = captionsOf(doc).find(c => c.added && c.voice === first)
    if (!like) continue
    const { in_delta: _in, out_delta: _out, ...ov } = like.ov || {}
    next = withItem(next, newId('captions'), { kind: 'captions', voice: id }, ov)
  }
  return next
}

/**
 * Copied parts put in at the playhead: shots behind `after`, one after the other;
 * words over the shot they were over when that was copied too, else over the one at `t`;
 * sounds from `t` on, as far apart as they were.
 */
export function paste(doc: Timeline, items: readonly TimelineItem[], after: string | null, t: number): { ids: string[]; change: Change } {
  const main = rowsOf(doc).main
  const ids: string[] = []
  const changes: Change[] = []
  const twins = new Map<string, string>()
  const add = (made: { id: string; change: Change } | null) => { if (made) { ids.push(made.id); changes.push(made.change) } return made }
  let behind = after
  for (const it of items) {
    if (it.kind !== 'clip' && it.kind !== 'still' && it.kind !== 'card') continue
    const made = add(duplicate(doc, it as VisualItem | CardItem, behind))!
    twins.set(it.id, made.id)
    behind = made.id
  }
  const over = shotFor(doc, t)?.shot ?? main[0]?.id
  for (const it of items) {
    if (it.kind !== 'text' && it.kind !== 'graphic') continue
    const twin = twins.get(it.over?.[0] || '')
    if (twin || over) add(duplicateOver(doc, it, twin ? { shot: twin, twin: true } : { shot: over! }))
  }
  const sounds = items.filter((it): it is AudioItem => it.kind === 'audio')
  const first = Math.min(...sounds.map(s => s.start))
  // At the very end nothing would be heard of them.
  const from = t >= doc.duration - 0.1 && !twins.size ? 0 : t
  for (const it of sounds) add(duplicateSound(doc, it, from + it.start - first))
  return { ids, change: e => changes.reduce((next, change) => change(next), e) }
}

/** A sound replaced by a new recording of `length` seconds, played whole from where the old one began. */
export function replaceSound(doc: Timeline, item: AudioItem, mediaId: number, length: number): Change {
  const base = item.base as { src_in?: number; src_out?: number } | null | undefined
  return e => {
    let next = swapClip(doc, item, mediaId)(e)
    next = setOverride(next, item.id, 'in_delta', r6(-Number(base?.src_in ?? item.src_in)))
    // The program's end of it is the new recording's when that is shorter.
    next = setOverride(next, item.id, 'out_delta', r6(length - Math.min(length, Number(base?.src_out ?? item.src_out))))
    // What starts earlier in the recording would start earlier in the video too.
    next = setOverride(next, item.id, 'shift', r6((Number(item.ov?.shift) || 0) + item.src_in) || undefined)
    return setOverride(next, item.id, 'trim_take', next.takes[(next.overrides[item.id]?.slot as string | undefined) ?? item.slot])
  }
}

/** Another clip as a new take of the item, picked at once. Other parts that play the same clip keep it. */
export function swapClip(doc: Timeline, item: VisualItem | AudioItem, mediaId: number): Change {
  const slot = item.slot
  if (doc.tracks.some(t => t.items.some(i => i.id !== item.id && 'slot' in i && i.slot === slot))) {
    const own = newId('clip')
    const both = item.media_id === mediaId ? [mediaId] : [item.media_id, mediaId]
    return e => setOverride(setAdded({ ...e, takes: { ...e.takes, [own]: `t${both.length}` } }, 'clips', own, both), item.id, 'slot', own)
  }
  const takes = doc.slots?.[slot]?.takes || []
  const have = takes.find(t => t.media_id === mediaId)
  const id = have?.id || `t${Math.max(0, ...takes.map(t => Number(/^t(\d+)$/.exec(t.id)?.[1]) || 0)) + 1}`
  return e => {
    const next = { ...e, takes: { ...e.takes, [slot]: id } }
    return have ? next : setAdded(next, 'clips', slot, [...(e.clips?.[slot] || []), mediaId])
  }
}
