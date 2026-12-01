import assert from 'node:assert/strict'
import test from 'node:test'
import { isPermanentDeleteEvent } from './usePermanentDeleteModifier.ts'

const keys = (over: Partial<Record<'ctrlKey' | 'altKey' | 'metaKey' | 'shiftKey', boolean>> = {}) => ({
  ctrlKey: false, altKey: false, metaKey: false, shiftKey: false, ...over,
})

test('only Alt (Option), alone, deletes permanently', () => {
  const skip = { altKey: true }
  const other = { ctrlKey: true }
  assert.equal(isPermanentDeleteEvent(keys(skip)), true)
  assert.equal(isPermanentDeleteEvent(keys()), false)
  assert.equal(isPermanentDeleteEvent(keys(other)), false)
  // Chords with other modifiers keep their own meaning.
  assert.equal(isPermanentDeleteEvent(keys({ ...skip, ...other })), false)
  assert.equal(isPermanentDeleteEvent(keys({ ...skip, shiftKey: true })), false)
  assert.equal(isPermanentDeleteEvent(keys({ ...skip, metaKey: true })), false)
  assert.equal(isPermanentDeleteEvent(null), false)
})
