import assert from 'node:assert/strict'
import test from 'node:test'

import {
  packRows,
  askedTransition, cutPoints, dropIndex, formatClock, formatShort, frameFloor, gainAt, gainPoints, holdsTime, isEdited, itemChanges, layoutMain,
  growRoom, lengthEdit, moveTo, nextCut, orderEdit, planTrim, previewLayout, readableWarnings, referenceFor, rowsOf, rulerLabel, rulerStep, speedEdit,
  seekTarget, sharesTake, shotAt, snapToFrame, sourceTime, stepFrames, transitionOf, trimLimits,
} from './timeline.ts'

const clip = (over: Record<string, any> = {}) => ({
  id: 'stalls', label: 'Stalls', kind: 'clip', track: 'V1', start: 2, duration: 3,
  slot: 'stalls', take: 't1', media_id: 7, src_in: 0.5, src_out: 3.5, speed: 1, hold: false,
  media_duration: 5, has_audio: true, ...over,
}) as any

test('clock formats round up through the minute', () => {
  assert.equal(formatClock(0), '0:00.0')
  assert.equal(formatClock(2.44), '0:02.4')
  assert.equal(formatClock(59.96), '1:00.0')
  assert.equal(formatClock(61.234, true), '1:01.23')
  assert.equal(formatShort(4.6), '0:05')
  assert.equal(formatShort(125), '2:05')
  assert.equal(formatClock(-3), '0:00.0')
})

test('a reference names the item id exactly, with its stretch of the video', () => {
  assert.deepEqual(referenceFor(clip(), 'Night market'), {
    kind: 'shot', refKey: 'video-item:stalls', label: 'Stalls (0:02–0:05)', breadcrumb: 'Night market',
  })
  const text = { id: 'cap', kind: 'text', track: 'text', start: 0, duration: 1.4, text: 'Every stall' } as any
  assert.equal(referenceFor(text, null).label, 'Every stall (0:00–0:01)')
})

test('source time follows the playhead, retimed, and stays inside the window', () => {
  const it = clip({ speed: 0.5 })
  assert.equal(sourceTime(it, 2), 0.5)
  assert.equal(sourceTime(it, 4), 1.5)
  assert.equal(sourceTime(it, 100), 3.5)
  assert.equal(sourceTime(clip({ hold: true, speed: 0 }), 4), 0.5)
})

test('an end trim moves the source window and lands on whole frames', () => {
  const it = clip({ speed: 2, duration: 1.5, src_out: 3.5, ov: { out_delta: 0.2 } })
  const p = planTrim(it, 'end', 0.23, 24)
  // 0.23 s is 5.52 frames: it lands on 6 frames.
  assert.equal(p.duration, snapToFrame(1.5 + 6 / 24, 24))
  assert.equal(p.edits.out_delta, Math.round((0.2 + 0.25 * 2) * 1e6) / 1e6)
  assert.equal(p.edits.trim_take, 't1')
  assert.equal(p.changed, true)
  // Under half a frame changes nothing.
  assert.equal(planTrim(clip(), 'end', 0.01, 24).changed, false)
})

test('an end dragged past the clip holds the last frame, up to ten seconds', () => {
  const p = planTrim(clip(), 'end', 3, 24)
  assert.equal(p.srcOut, 5)
  assert.equal(p.freeze, 1.5)
  assert.deepEqual(p.edits, { out_delta: 1.5, freeze: 1.5, trim_take: 't1' })
  const far = planTrim(clip(), 'end', 100, 24)
  assert.equal(far.freeze, 10)
  assert.equal(far.limited, true)
  // Back in from a hold: the hold goes first, then the window.
  const held = clip({ duration: 4.5, src_out: 5, freeze: 1.5, ov: { out_delta: 1.5, freeze: 1.5, trim_take: 't1' } })
  assert.deepEqual(planTrim(held, 'end', -1, 24).edits, { out_delta: 1.5, freeze: 0.5, trim_take: 't1' })
  assert.deepEqual(planTrim(held, 'end', -2, 24).edits, { out_delta: 1, freeze: 0, trim_take: 't1' })
})

test('a start trim ripples: the item keeps its start and gets shorter', () => {
  const p = planTrim(clip(), 'start', 0.4, 24)
  assert.equal(p.duration, Math.round((3 - 10 / 24) * 1e6) / 1e6)
  assert.ok(Math.abs(p.srcIn - (0.5 + 10 / 24)) < 1e-5)
  // Never before the take starts: 0.5 s of it is before src_in.
  const back = planTrim(clip(), 'start', -10, 24)
  assert.equal(back.edits.in_delta, -0.5)
  assert.equal(back.limited, true)
  assert.deepEqual(trimLimits(clip(), 'end', 24), [-2.791667, 11.5])
})

test('trims made on another take start from nothing', () => {
  const it = clip({ take: 't2', ov: { in_delta: 1, out_delta: -1, trim_take: 't1' } })
  assert.equal(planTrim(it, 'end', -0.5, 24).edits.out_delta, -0.5)
  // The length it was given carries over; a trim goes on from there.
  const carried = clip({ take: 't2', src_in: 0, src_out: 1, duration: 1, base: { src_out: 2 }, edited: ['out_delta'], ov: { in_delta: 0.5, out_delta: -0.5, trim_take: 't1' } })
  assert.deepEqual(planTrim(carried, 'end', 0.5, 24).edits, { out_delta: -0.5, freeze: 0, trim_take: 't2' })
  assert.deepEqual(itemChanges(carried).map(c => c.name), ['start', 'end'])
})

test('a still, a card or a held frame trims its length from either edge', () => {
  const still = clip({ kind: 'still', ov: { dur_delta: -0.5 } })
  assert.deepEqual(planTrim(still, 'end', 1, 24).edits, { dur_delta: 0.5 })
  assert.deepEqual(planTrim(still, 'start', 1, 24).edits, { dur_delta: -1.5 })
  const card = { id: 'title-card', kind: 'card', track: 'V1', start: 0, duration: 2, color: '#000' } as any
  assert.deepEqual(planTrim(card, 'end', -0.5, 24).edits, { dur_delta: -0.5 })
  assert.deepEqual(planTrim(clip({ hold: true }), 'end', 1, 24).edits, { dur_delta: 1 })
  assert.deepEqual(lengthEdit(clip(), 4, 24), { out_delta: 1, freeze: 0, trim_take: 't1' })
})

const doc = (over: Record<string, any> = {}) => {
  const main = [
    { id: 'a', kind: 'card', track: 'V1', start: 0, duration: 2, color: '#000', transition: { kind: 'cut', duration: 0 }, base: { transition: { kind: 'dissolve', duration: 0.5 } } },
    { id: 'b', kind: 'card', track: 'V1', start: 1.5, duration: 2, color: '#111', transition: { kind: 'dissolve', duration: 0.5 } },
    { id: 'c', kind: 'card', track: 'V1', start: 3.5, duration: 1, color: '#222', transition: { kind: 'dip', duration: 0.5, color: '#000000' } },
  ]
  return {
    width: 320, height: 180, fps: 24, background: '#000', duration: 4.5, params: [], slots: {}, orphans: [],
    tracks: [
      { id: 'text', kind: 'text', items: [
        { id: 'cap', kind: 'text', track: 'text', text: 'Hi', over: ['b'], start: 1.5, duration: 2 },
        { id: 'note', kind: 'text', track: 'text', text: 'At', over: [], start: 2, duration: 1 },
      ] },
      { id: 'V2', kind: 'video', items: [{ id: 'pip', kind: 'still', track: 'V2', over: ['c'], follows: 'c', start: 3.5, duration: 1 }] },
      { id: 'V1', kind: 'video', items: main },
      { id: 'audio', kind: 'audio', items: [{ id: 'm', kind: 'audio', track: 'audio', start: 0, duration: 4.5 }] },
    ],
    order: { program: ['a', 'b', 'c'], hand: false },
    ...over,
  } as any
}

test('the main track lays out like the program: overlaps, dips and shortened transitions', () => {
  const placed = layoutMain([
    { id: 'a', duration: 2, transition: { kind: 'cut', duration: 0 } },
    { id: 'b', duration: 0.5, transition: { kind: 'dissolve', duration: 1 } },
    { id: 'c', duration: 1, transition: { kind: 'cut', duration: 0 } },
    { id: 'd', duration: 1, transition: { kind: 'dip', duration: 0.5, color: '#000000' } },
  ], 24)
  // A dissolve longer than 0.8 of the incoming shot is shortened, to a whole frame.
  assert.deepEqual(placed[1].transition, { kind: 'dissolve', duration: 0.375, asked: 1 })
  assert.equal(placed[1].start, Math.round((2 - placed[1].transition.duration) * 1e6) / 1e6)
  // A dip does not overlap: the outgoing item fades out over half of it.
  assert.equal(placed[3].start, Math.round((placed[2].start + 1) * 1e6) / 1e6)
  assert.deepEqual(placed[2].out, { kind: 'dip', duration: 0.25, color: '#000000' })
})

test('a trim preview ripples the rest, and what is shown over items follows them', () => {
  const lay = previewLayout(doc(), { durations: { a: 1 } })
  assert.deepEqual(lay.at.b, { start: 0.5, duration: 2 })
  assert.deepEqual(lay.at.c, { start: 2.5, duration: 1 })
  assert.deepEqual(lay.at.cap, { start: 0.5, duration: 2 })
  assert.deepEqual(lay.at.pip, { start: 2.5, duration: 1 })
  // Text and sound placed in time stay where they are.
  assert.deepEqual(lay.at.note, { start: 2, duration: 1 })
  assert.deepEqual(lay.at.m, { start: 0, duration: 4.5 })
  assert.equal(lay.duration, 3.5)
})

test('reordering moves transitions with their items and carries text inside one shot', () => {
  const lay = previewLayout(doc(), { order: ['b', 'a', 'c'] })
  // b is first now: no transition in. a keeps the dissolve it asked for.
  assert.equal(lay.main[0].transition.kind, 'cut')
  assert.deepEqual(lay.at.b, { start: 0, duration: 2 })
  assert.equal(lay.main[1].transition.kind, 'dissolve')
  assert.deepEqual(lay.at.a, { start: 1.5, duration: 2 })
  // "At" sat inside b; it moves with it.
  assert.deepEqual(lay.at.note, { start: 0.5, duration: 1 })
  assert.deepEqual(moveTo(['a', 'b', 'c'], 'a', 2), ['b', 'c', 'a'])
  assert.equal(dropIndex([{ id: 'a', start: 0, duration: 2 }, { id: 'b', start: 2, duration: 2 }, { id: 'c', start: 4, duration: 1 }], 'a', 3.5), 1)
  assert.deepEqual(askedTransition(doc().tracks[2].items[0]), { kind: 'dissolve', duration: 0.5 })
})

test('a hand order equal to the program is no order', () => {
  assert.deepEqual(orderEdit(doc(), ['b', 'a', 'c'], false), ['b', 'a', 'c'])
  assert.equal(orderEdit(doc(), ['a', 'b', 'c'], false), undefined)
  assert.equal(orderEdit(doc(), ['a', 'b', 'c'], true), null)
  assert.equal(orderEdit(doc({ order: { program: ['a', 'b', 'c'], hand: true } }), ['a', 'b', 'c'], false), null)
})

test('the picture is the source frame on screen, sought in its middle', () => {
  // 0.52 s at 24 fps is in frame 12.
  assert.equal(seekTarget(0.52, 24), 12.5 / 24)
  // Exactly on a boundary is that frame, not the one before.
  assert.equal(seekTarget(1, 24), 24.5 / 24)
  // Never past the window or the take.
  assert.equal(seekTarget(3, 24, 2), 47.5 / 24)
  assert.equal(seekTarget(9, 24, null, 3), 71.5 / 24)
  assert.equal(frameFloor(1.0416, 24), 1)
  assert.equal(stepFrames(1, 24, 1), Math.round(25 / 24 * 1e6) / 1e6)
  assert.equal(stepFrames(0.02, 24, -1), Math.round(-1 / 24 * 1e6) / 1e6)
})

test('cuts are where the main track changes shot', () => {
  assert.deepEqual(cutPoints(doc()), [0, 1.5, 3.5, 4.5])
  assert.equal(nextCut(doc(), 1.5, 1), 3.5)
  assert.equal(nextCut(doc(), 1.5, -1), 0)
  assert.equal(nextCut(doc(), 4.5, 1), 4.5)
})

test('the program notes name items by their labels', () => {
  const d = doc({ warnings: ["the dissolve into 'b' was shortened"] })
  d.tracks[2].items[1].label = 'Stalls'
  assert.deepEqual(readableWarnings(d), ['The dissolve into “Stalls” was shortened'])
})

test('sound gain follows gain, envelope and fades', () => {
  const a = { id: 'm', kind: 'audio', track: 'audio', start: 0, duration: 10, gain_db: -6, fade_in: 1, fade_out: 2,
    envelope: [{ t: 4, db: 0 }, { t: 6, db: -6 }], slot: 'm', take: 'a', media_id: 1, src_in: 0, src_out: 10 } as any
  const db = (g: number) => Math.round(20 * Math.log10(g) * 100) / 100
  assert.equal(gainAt(a, 0), 0)
  assert.equal(db(gainAt(a, 2)), -6)
  assert.equal(db(gainAt(a, 5)), -9)
  assert.equal(db(gainAt(a, 7)), -12)
  assert.ok(Math.abs(gainAt(a, 9) - 0.5 * 10 ** (-12 / 20)) < 1e-9)
  assert.deepEqual(gainPoints(a, 3), [4, 6, 8, 10])
})

test('rows sort tracks top layer first into the strip', () => {
  const doc = { tracks: [
    { id: 'text', kind: 'text', items: [{ id: 'cap' }] },
    { id: 'V2', kind: 'video', items: [{ id: 'pip' }] },
    { id: 'V1', kind: 'video', items: [{ id: 'a' }, { id: 'b' }] },
    { id: 'audio', kind: 'audio', items: [{ id: 'm' }] },
  ] } as any
  const rows = rowsOf(doc)
  assert.deepEqual(rows.main.map(i => i.id), ['a', 'b'])
  assert.deepEqual(rows.overlay.map(i => i.id), ['pip'])
  assert.deepEqual(rows.text.map(i => i.id), ['cap'])
  assert.deepEqual(rows.audio.map(i => i.id), ['m'])
  assert.deepEqual(rowsOf(null).main, [])
})

test('hand changes group the override keys as the person names them', () => {
  const it = clip({ ov: { in_delta: 0.2, out_delta: -0.1, freeze: 0, volume_db: -3, transition: null } })
  assert.deepEqual(itemChanges(it).map(c => [c.label, c.keys]), [['Start', ['in_delta']], ['End', ['out_delta']], ['Volume', ['volume_db']]])
  // Trims made on another take are not in effect.
  assert.deepEqual(itemChanges(clip({ take: 't2', ov: { in_delta: 0.2, trim_take: 't1', speed: 2 } })).map(c => c.name), ['speed'])
  assert.equal(isEdited(clip()), false)
  assert.equal(isEdited(clip({ edited: ['dur_delta'] })), true)
  assert.deepEqual(transitionOf(clip()), { kind: 'cut', duration: 0 })
  assert.equal(rulerStep(100), 1)
  assert.equal(rulerStep(10), 10)
  assert.equal(rulerLabel(61, 1), '1:01')
  assert.equal(rulerLabel(1.5, 0.5), '0:01.5')
  assert.equal(rulerLabel(2, 0.5), '0:02.0')
})

test('a time rounded a hair under its frame is on that frame', () => {
  assert.equal(frameFloor(4.041666, 24), 4.041667)
  assert.equal(frameFloor(4.0416, 24), 4)
})

test('the shot on screen, and who else plays its clip', () => {
  const doc = { duration: 7, slots: {}, tracks: [
    { id: 'V1', kind: 'video', items: [
      clip({ id: 'a', start: 0, duration: 3 }), clip({ id: 'b', start: 2.5, duration: 2.5, slot: 'other' }), clip({ id: 'c', start: 5, duration: 2 }),
    ] },
  ] } as any
  const [a, b, c] = rowsOf(doc).main
  // In a transition both are on screen; the one coming in is the one to pick.
  assert.equal(holdsTime(a, 2.7, 7), true)
  assert.equal(holdsTime(a, 3, 7), false)
  assert.equal(shotAt(doc, 2.7)?.id, 'b')
  assert.equal(shotAt(doc, 5)?.id, 'c')
  // The video's very end is still its last shot.
  assert.equal(holdsTime(c, 7, 7), true)
  assert.equal(holdsTime(b, 7, 7), false)
  assert.equal(shotAt(null, 0), null)
  assert.deepEqual(sharesTake(doc, a).map(i => i.id), ['c'])
  assert.deepEqual(sharesTake(doc, b), [])
})

test('what overlaps in time gets rows of its own', () => {
  const at = (id: string, start: number, duration: number) => ({ id, start, duration })
  const rows = packRows([at('music', 0, 10), at('v2', 3.6, 2), at('v1', 1, 3), at('v3', 4.5, 1)])
  assert.deepEqual(rows.map(r => r.map(i => i.id)), [['music'], ['v1', 'v2'], ['v3']])
})

// ---- cuts at set times -----------------------------------------------------------------

const beatDoc = (last = 2) => ({
  fps: 24, duration: 4 + last, order: { program: ['a', 'b', 'c'], hand: false }, tracks: [{ id: 'V1', kind: 'video', items: [
    clip({ id: 'a', start: 0, duration: 2, src_in: 0, src_out: 2, media_duration: 5, until: true } as any),
    clip({ id: 'b', start: 2, duration: 2, src_in: 0, src_out: 2, media_duration: 5, until: true } as any),
    clip({ id: 'c', start: 4, duration: last, src_in: 0, src_out: last, media_duration: 5 } as any),
  ] }],
}) as any

test('a slower shot keeps a cut at a set time and shows less of its clip', () => {
  const d = beatDoc()
  const [a, , c] = d.tracks[0].items
  assert.deepEqual(speedEdit(d, a, 0.5), { speed: 0.5, out_delta: -1, trim_take: 't1' })
  assert.deepEqual(speedEdit(d, a, 2), { speed: 2, out_delta: 2, trim_take: 't1' })
  // Never past the end of the clip.
  assert.equal(speedEdit(d, a, 4).out_delta, 3)
  // Nothing after it is at a set time: its length follows, as ever.
  assert.deepEqual(speedEdit(d, c, 0.5), { speed: 0.5 })
})

test('a longer shot does not squeeze the one that makes up for it', () => {
  const d = beatDoc()
  assert.equal(growRoom(d, 'a'), 1.5)
  assert.equal(growRoom(d, 'c'), Infinity)
  assert.equal(growRoom({ ...d, order: { program: ['a', 'b', 'c', 'new'], hand: true } }, 'new'), Infinity)
  assert.equal(planTrim(d.tracks[0].items[0], 'end', 10, 24, 1.5).duration, 3.5)
  assert.equal(planTrim(d.tracks[0].items[0], 'end', -1, 24, 1.5).duration, 1)
})
