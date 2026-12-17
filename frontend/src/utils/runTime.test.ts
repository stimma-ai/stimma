import assert from 'node:assert/strict'
import { test } from 'node:test'
import { estimateTimeLeft, formatClipLength, formatTimeLeft, nextProgressAnchor } from './runTime.ts'

test('clip length reads like a player clock', () => {
  assert.equal(formatClipLength(8.2), '0:08')
  assert.equal(formatClipLength(362), '6:02')
  assert.equal(formatClipLength(3850), '1:04:10')
  assert.equal(formatClipLength(0), '')
  assert.equal(formatClipLength(null), '')
  assert.equal(formatClipLength(Number.NaN), '')
})

test('time left rounds up to whole minutes', () => {
  assert.equal(formatTimeLeft(5), '1m')
  assert.equal(formatTimeLeft(29 * 60), '29m')
  assert.equal(formatTimeLeft(72 * 60), '1h 12m')
  assert.equal(formatTimeLeft(3600), '1h')
  assert.equal(formatTimeLeft(null), '')
  assert.equal(formatTimeLeft(72 * 60, { short: true }), '1h')
  assert.equal(formatTimeLeft(29 * 60, { short: true }), '29m')
})

test('no estimate until the run has been watched long enough', () => {
  const anchor = { t: 0, p: 0.1 }
  assert.equal(estimateTimeLeft(anchor, 0.2, 29_000), null)
  assert.equal(estimateTimeLeft(anchor, 0.105, 60_000), null)
  assert.equal(estimateTimeLeft(null, 0.2, 60_000), null)
  assert.equal(estimateTimeLeft(anchor, 1, 60_000), null)
})

test('estimate extrapolates the observed rate', () => {
  // 10% in 60s from the anchor; 70% to go takes 420s.
  assert.ok(Math.abs(estimateTimeLeft({ t: 0, p: 0.2 }, 0.3, 60_000)! - 420) < 1e-6)
})

test('the pace is measured from the first tick that moves', () => {
  // A "started" report, then model loading, then the first real tick.
  let entry: any = { progress: 0.1, anchor: nextProgressAnchor(undefined, 0.1, 0) }
  assert.equal(entry.anchor, null)
  entry = { progress: 0.1, anchor: nextProgressAnchor(entry, 0.1, 90_000) }
  assert.equal(entry.anchor, null)
  entry = { progress: 0.14, anchor: nextProgressAnchor(entry, 0.14, 95_000) }
  assert.deepEqual(entry.anchor, { t: 95_000, p: 0.14 })
  assert.deepEqual(nextProgressAnchor(entry, 0.2, 130_000), { t: 95_000, p: 0.14 })
  // A retry starts back at the beginning.
  assert.equal(nextProgressAnchor(entry, 0.05, 140_000), null)
})
