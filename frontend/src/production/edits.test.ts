import assert from 'node:assert/strict'
import test from 'node:test'

import {
  chooseTake, diffPaths, discardOrphans, emptyEdits, hasEdits, mergeEdits, normalizeEdits, patchEdits, rebaseEdits,
  sameEdits, setOrder, tidyEdits, setOverride, setParam, undoOverride,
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
  assert.deepEqual(rebaseEdits(later, submitted, {}), { overrides: { a: { mute: true } }, takes: { s: 't2' }, params: { pace: 1.3 } })
  assert.equal(hasEdits(rebaseEdits(submitted, submitted, {})), false)
  assert.ok(sameEdits({ overrides: {}, takes: {}, params: { a: 1, b: 2 } }, { params: { b: 2, a: 1 }, takes: {}, overrides: {} }))
})

test('the order by hand is part of the draft', () => {
  assert.deepEqual(normalizeEdits({ order: ['b', 'a', 3] }).order, ['b', 'a'])
  assert.equal(normalizeEdits({ order: null }).order, null)
  assert.equal('order' in normalizeEdits({}), false)
  const e = setOrder(emptyEdits(), ['b', 'a'])
  assert.equal(hasEdits(e), true)
  assert.equal(hasEdits(setOrder(e, undefined)), false)
  // null takes a stored order back to the program's: still a change.
  assert.equal(hasEdits(setOrder(emptyEdits(), null)), true)
  assert.deepEqual(mergeEdits(setOrder(emptyEdits(), ['a', 'b']), setOrder(emptyEdits(), ['b', 'a'])).order, ['b', 'a'])
  assert.deepEqual(mergeEdits(setOrder(emptyEdits(), ['a', 'b']), emptyEdits()).order, ['a', 'b'])
  assert.equal(sameEdits(setOrder(emptyEdits(), ['a', 'b']), setOrder(emptyEdits(), ['b', 'a'])), false)
  assert.deepEqual(rebaseEdits(setOrder(emptyEdits(), ['b', 'a']), emptyEdits(), {}).order, ['b', 'a'])
  assert.equal('order' in rebaseEdits(setOrder(emptyEdits(), ['b', 'a']), setOrder(emptyEdits(), ['b', 'a']), {}), false)
})

test('new keys merge and undo like the others', () => {
  const saved = { overrides: { a: { frame: { mode: 'fit' }, hidden: true } }, takes: {}, params: {} } as any
  const draft = setOverride(emptyEdits(), 'a', 'speed', 2)
  assert.deepEqual(mergeEdits(saved, draft).overrides.a, { frame: { mode: 'fit' }, hidden: true, speed: 2 })
  // Putting a shot back that was removed in the saved version.
  assert.deepEqual(undoOverride(draft, 'a', ['hidden']).overrides.a, { speed: 2, hidden: null })
  assert.deepEqual(discardOrphans(setOverride(emptyEdits(), 'x', 'freeze', 1), [{ id: 'x', keys: ['freeze'] }]).overrides, {})
})

test('a step is patched onto whatever the draft is now', () => {
  const before = setOverride(emptyEdits(), 'a', 'mute', true)
  const after = setOrder(setOverride(before, 'a', 'speed', 2), ['b', 'a'])
  assert.deepEqual(diffPaths(before, after).map(p => p.join('.')).sort(), ['o.a.speed', 'order'])
  // Something else changed since: it stays.
  const now = setParam(after, 'pace', 1.2)
  assert.deepEqual(patchEdits(now, after, before), setParam(before, 'pace', 1.2))
})

test('a draft is restated over a saved version', () => {
  // Saved: a.out_delta -1 (made on top of a program value), and the order. Before it: a.mute only.
  const submitted = setOrder(setOverride(setOverride(emptyEdits(), 'a', 'out_delta', -1), 'a', 'mute', true), ['b', 'a'])
  const older = setOverride(emptyEdits(), 'a', 'mute', true)
  const base = { '["o","a","out_delta"]': null, '["order"]': null }
  // Over the new version, getting back to `older` means taking out_delta and the order back to the program.
  assert.deepEqual(rebaseEdits(older, submitted, base), { overrides: { a: { out_delta: null } }, takes: {}, params: {}, order: null })
  // A key the old version had saved goes back to that value, not the program's.
  assert.deepEqual(rebaseEdits(emptyEdits(), setParam(emptyEdits(), 'pace', 1.3), { '["p","pace"]': 1.1 }).params, { pace: 1.1 })
  assert.equal(hasEdits(rebaseEdits(submitted, submitted, base)), false)
})

test('a value put back to what it was is no change', () => {
  const base = { '["t","s"]': 't1', '["o","a","out_delta"]': null, '["o","a","trim_take"]': null, '["o","b","mute"]': true, '["p","pace"]': 1 }
  let e = chooseTake(emptyEdits(), 's', 't1')
  e = setOverride(setOverride(e, 'a', 'out_delta', 0), 'a', 'trim_take', 't1')
  e = setParam(setOverride(e, 'b', 'mute', true), 'pace', 1)
  assert.deepEqual(tidyEdits(e, base), emptyEdits())
  const kept = setOverride(chooseTake(emptyEdits(), 's', 't2'), 'b', 'mute', null)
  assert.deepEqual(tidyEdits(kept, base), kept)
})
