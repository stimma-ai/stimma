import assert from 'node:assert/strict'
import test from 'node:test'

import {
  chooseTake, discardOrphans, editsSince, emptyEdits, hasEdits, mergeEdits, normalizeEdits, sameEdits, setOverride,
  setParam, undoOverride,
} from './edits.ts'

test('a draft from the wire is always well formed', () => {
  assert.deepEqual(normalizeEdits(null), emptyEdits())
  assert.deepEqual(normalizeEdits({ overrides: { a: { mute: true }, b: 3 }, takes: { s: 't2', x: 4 }, params: { pace: 1.2 } }), {
    overrides: { a: { mute: true } }, takes: { s: 't2' }, params: { pace: 1.2 },
  })
})

test('edits never change the draft they start from', () => {
  const start = emptyEdits()
  const a = setOverride(start, 'stalls', 'in_delta', 0.4)
  const b = chooseTake(a, 'arrive', 't2')
  const c = setParam(b, 'pace', 1.2)
  assert.deepEqual(start, emptyEdits())
  assert.deepEqual(a, { overrides: { stalls: { in_delta: 0.4 } }, takes: {}, params: {} })
  assert.deepEqual(c, { overrides: { stalls: { in_delta: 0.4 } }, takes: { arrive: 't2' }, params: { pace: 1.2 } })
  assert.equal(hasEdits(start), false)
  assert.equal(hasEdits(c), true)
})

test('undefined drops a key and an empty item disappears', () => {
  const e = setOverride(setOverride(emptyEdits(), 'a', 'mute', true), 'a', 'mute', undefined)
  assert.deepEqual(e.overrides, {})
  assert.equal(hasEdits(chooseTake(chooseTake(emptyEdits(), 's', 't'), 's', undefined)), false)
})

test('undo drops a draft change, and turns a saved one back to the program', () => {
  const draft = setOverride(emptyEdits(), 'a', 'in_delta', 0.3)
  assert.deepEqual(undoOverride(draft, 'a', ['in_delta', 'out_delta']).overrides, { a: { out_delta: null } })
  assert.deepEqual(undoOverride(emptyEdits(), 'b', ['text']).overrides, { b: { text: null } })
})

test('orphans are discarded key by key', () => {
  const draft = setOverride(setOverride(emptyEdits(), 'gone', 'dur_delta', 1), 'kept', 'mute', true)
  const next = discardOrphans(draft, [{ id: 'gone', keys: ['dur_delta'] }, { id: 'saved-gone', keys: ['text'] }])
  assert.deepEqual(next.overrides, { kept: { mute: true }, 'saved-gone': { text: null } })
})

test('a draft merges over saved edits key by key', () => {
  const saved = { overrides: { a: { in_delta: 0.2, mute: true }, b: { text: 'Hi' } }, takes: { s: 't1', u: 't3' }, params: { pace: 1, music: true } }
  const draft = { overrides: { a: { in_delta: 0.5 }, c: { dur_delta: -1 } }, takes: { s: 't2' }, params: { pace: 1.4 } }
  assert.deepEqual(mergeEdits(saved, draft), {
    overrides: { a: { in_delta: 0.5, mute: true }, b: { text: 'Hi' }, c: { dur_delta: -1 } },
    takes: { s: 't2', u: 't3' },
    params: { pace: 1.4, music: true },
  })
})

test('edits made while a version saves are what remain after it', () => {
  const submitted = setParam(setOverride(emptyEdits(), 'a', 'in_delta', 0.2), 'pace', 1.2)
  const later = chooseTake(setOverride(setParam(submitted, 'pace', 1.3), 'a', 'mute', true), 's', 't2')
  assert.deepEqual(editsSince(later, submitted), { overrides: { a: { mute: true } }, takes: { s: 't2' }, params: { pace: 1.3 } })
  assert.equal(hasEdits(editsSince(submitted, submitted)), false)
  assert.ok(sameEdits({ overrides: {}, takes: {}, params: { a: 1, b: 2 } }, { params: { b: 2, a: 1 }, takes: {}, overrides: {} }))
})
