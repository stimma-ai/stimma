import assert from 'node:assert/strict'
import test from 'node:test'

import {
  formatClock, formatShort, gainAt, gainPoints, isEdited, itemChanges, lengthEdit, referenceFor, rowsOf,
  rulerStep, sourceTime, transitionOf, trimEdit, trimGhost, trimLimits,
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

test('an end trim on a clip moves its source window, in source seconds', () => {
  const it = clip({ speed: 2, ov: { out_delta: 0.2 } })
  assert.deepEqual(trimEdit(it, 'end', 0.25), { key: 'out_delta', value: 0.7 })
  assert.deepEqual(trimEdit(clip(), 'start', 0.4), { key: 'in_delta', value: 0.4 })
  // Never past the media: 1.5 s of take is left after src_out.
  assert.deepEqual(trimEdit(clip(), 'end', 10), { key: 'out_delta', value: 1.5 })
  // Never before the take starts.
  assert.deepEqual(trimEdit(clip(), 'start', -10), { key: 'in_delta', value: -0.5 })
  // Never shorter than the minimum length.
  assert.deepEqual(trimLimits(clip(), 'end'), [-2.8, 1.5])
})

test('a still, a card or a held frame trims its length', () => {
  const still = clip({ kind: 'still', ov: { dur_delta: -0.5 } })
  assert.deepEqual(trimEdit(still, 'end', 1), { key: 'dur_delta', value: 0.5 })
  assert.deepEqual(trimEdit(still, 'start', 1), { key: 'dur_delta', value: -1.5 })
  const card = { id: 'title-card', kind: 'card', track: 'V1', start: 0, duration: 2, color: '#000' } as any
  assert.deepEqual(trimEdit(card, 'end', -0.5), { key: 'dur_delta', value: -0.5 })
  assert.deepEqual(trimEdit(clip({ hold: true }), 'end', 1), { key: 'dur_delta', value: 1 })
})

test('the ghost shows the trimmed extent, clamped like the edit', () => {
  assert.deepEqual(trimGhost(clip(), 'start', 0.5), { start: 2.5, duration: 2.5 })
  assert.deepEqual(trimGhost(clip(), 'end', 9), { start: 2, duration: 4.5 })
  assert.deepEqual(lengthEdit(clip(), 4), { key: 'out_delta', value: 1 })
  assert.deepEqual(lengthEdit(clip(), 0), { key: 'out_delta', value: -2.8 })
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
  const it = clip({ ov: { in_delta: 0.2, out_delta: -0.1, volume_db: -3, transition: null } })
  assert.deepEqual(itemChanges(it).map(c => [c.label, c.keys]), [['Trim', ['in_delta', 'out_delta']], ['Volume', ['volume_db']]])
  assert.equal(isEdited(clip()), false)
  assert.equal(isEdited(clip({ edited: ['dur_delta'] })), true)
  assert.deepEqual(transitionOf(clip()), { kind: 'cut', duration: 0 })
  assert.equal(rulerStep(100), 1)
  assert.equal(rulerStep(10), 10)
})
