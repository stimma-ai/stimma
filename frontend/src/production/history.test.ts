import assert from 'node:assert/strict'
import test from 'node:test'

import { emptyEdits, setOverride, setParam } from './edits.ts'
import { closeStep, emptyHistory, heldAfter, rebaseHistory, record, redoStep, undoStep } from './history.ts'

test('undo and redo walk the steps, one gesture each', () => {
  const e0 = emptyEdits()
  const e1 = setOverride(e0, 'a', 'out_delta', -0.5)
  const e2 = setOverride(e1, 'b', 'mute', true)
  let h = record(emptyHistory(), e0, e1, { now: 0 })
  h = record(h, e1, e2, { now: 10 })
  const u1 = undoStep(h, e2)!
  assert.deepEqual(u1.draft, e1)
  const u2 = undoStep(u1.history, u1.draft)!
  assert.deepEqual(u2.draft, e0)
  assert.equal(undoStep(u2.history, u2.draft), null)
  const r1 = redoStep(u2.history, u2.draft)!
  assert.deepEqual(r1.draft, e1)
  // A new change after an undo drops what could have been redone.
  const h2 = record(r1.history, r1.draft, setParam(r1.draft, 'pace', 2), { now: 20 })
  assert.equal(h2.redo.length, 0)
})

test('a burst of the same change is one step', () => {
  let h = emptyHistory()
  let d = emptyEdits()
  for (let i = 1; i <= 5; i++) {
    const next = setOverride(d, 'a', 'speed', 1 + i / 10)
    h = record(h, d, next, { group: 'a:speed', now: i * 100 })
    d = next
  }
  assert.equal(h.undo.length, 1)
  assert.deepEqual(undoStep(h, d)!.draft, emptyEdits())
  // A pause, or another kind of change, starts a new step.
  const later = record(h, d, setOverride(d, 'a', 'speed', 3), { group: 'a:speed', now: 5000 })
  assert.equal(later.undo.length, 2)
})

test('steps survive a saved version', () => {
  const e0 = emptyEdits()
  const e1 = setOverride(e0, 'a', 'out_delta', -0.5)
  // The value before the change was the program's.
  let h = record(emptyHistory(), e0, e1, { now: 0, valueOf: () => null })
  h = rebaseHistory(h, e1)
  // After saving, the draft is empty; undo takes the trim back to the program.
  const u = undoStep(h, emptyEdits())!
  assert.deepEqual(u.draft.overrides, { a: { out_delta: null } })
  const r = redoStep(u.history, u.draft)!
  assert.deepEqual(r.draft, emptyEdits())
})

test('a step closed before a save takes nothing more in', () => {
  const [a, b, c] = ['One', 'Two', 'Three'].map(text => setOverride(emptyEdits(), 'w', 'text', text))
  let h = record(emptyHistory(), emptyEdits(), a, { group: 'w:text', now: 0 })
  h = record(h, a, b, { group: 'w:text', now: 100 })
  assert.equal(h.undo.length, 1)
  h = record(closeStep(h), b, c, { group: 'w:text', now: 200 })
  assert.equal(h.undo.length, 2)
})

test('a download stays with the version that has what it was asked for', () => {
  const [a, b] = ['One', 'Two'].map(text => setOverride(emptyEdits(), 'w', 'text', text))
  // Asked for with nothing changed: a version saved later is not it.
  assert.deepEqual(heldAfter({ edits: emptyEdits(), media: 100 }, a, {}, 101), { edits: emptyEdits(), media: 100 })
  // With what is being saved: that version, and not the next one either.
  const got = heldAfter({ edits: a, media: 100 }, a, {}, 101)
  assert.deepEqual(got, { edits: emptyEdits(), media: 101 })
  assert.deepEqual(heldAfter(got, b, {}, 102), got)
  // With something more: what is left is to be saved over that one.
  assert.deepEqual(heldAfter({ edits: b, media: 100 }, a, {}, 101), { edits: b, media: 101 })
})
