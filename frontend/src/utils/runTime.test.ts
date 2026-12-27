import assert from 'node:assert/strict'
import { test } from 'node:test'
import { formatClipLength } from './runTime.ts'

test('clip length reads like a player clock', () => {
  assert.equal(formatClipLength(8.2), '0:08')
  assert.equal(formatClipLength(362), '6:02')
  assert.equal(formatClipLength(3850), '1:04:10')
  assert.equal(formatClipLength(0), '')
  assert.equal(formatClipLength(null), '')
  assert.equal(formatClipLength(Number.NaN), '')
})
