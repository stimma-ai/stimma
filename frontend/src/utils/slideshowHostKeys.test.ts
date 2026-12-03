import assert from 'node:assert/strict'
import test from 'node:test'

import { expiresSoon, flowActionForKey, isHostKey, starsForKey, versionIndexForKey } from './slideshowHostKeys.ts'

test('only plain key presses reach a host', () => {
  assert.equal(isHostKey({ key: 'ArrowUp' } as any), true)
  assert.equal(isHostKey({ shiftKey: true }), false)
  assert.equal(isHostKey({ metaKey: true }), false)
  assert.equal(isHostKey({ ctrlKey: true }), false)
  assert.equal(isHostKey({ altKey: true }), false)
})

test('1–5 rate a stars sheet; the current number clears it', () => {
  assert.equal(starsForKey('4', null), 4)
  assert.equal(starsForKey('4', 2), 4)
  assert.equal(starsForKey('4', 4), null)
  assert.equal(starsForKey('1', undefined), 1)
})

test('other keys are not ratings', () => {
  for (const key of ['0', '6', 'k', '[', 'ArrowUp', '44']) assert.equal(starsForKey(key, 3), undefined)
})

test('[ and ] step versions and stop at the ends', () => {
  assert.equal(versionIndexForKey('[', 2, 4), 1)
  assert.equal(versionIndexForKey(']', 2, 4), 3)
  assert.equal(versionIndexForKey(']', 3, 4), 3)
  assert.equal(versionIndexForKey('[', 0, 4), 0)
  assert.equal(versionIndexForKey('k', 1, 4), undefined)
})

test('flow keys follow the candidate state', () => {
  assert.equal(flowActionForKey('ArrowUp', 'awaiting'), 'approve')
  assert.equal(flowActionForKey('w', 'awaiting'), 'approve')
  assert.equal(flowActionForKey('ArrowDown', 'awaiting'), 'replace')
  assert.equal(flowActionForKey('s', 'awaiting'), 'replace')
  assert.equal(flowActionForKey('ArrowUp', 'approved'), 'next')
  assert.equal(flowActionForKey('s', 'approved'), 'unapprove')
})

test('without an approval the slideshow keeps its own up and down', () => {
  assert.equal(flowActionForKey('ArrowUp', null), null)
  assert.equal(flowActionForKey('ArrowDown', 'failed'), null)
  assert.equal(flowActionForKey('ArrowDown', 'pending'), null)
  assert.equal(flowActionForKey('d', 'awaiting'), null)
})

test('auto-trash shows its time only in the last hour', () => {
  assert.equal(expiresSoon('38m'), true)
  assert.equal(expiresSoon('1h 10m'), false)
  assert.equal(expiresSoon('2d'), false)
  assert.equal(expiresSoon(null), false)
})
