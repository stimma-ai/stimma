import assert from 'node:assert/strict'
import test from 'node:test'
import { headingLevels, labelText, readLabels, toggleGroups, varyingNames, visibleIndices } from './gridToggles.ts'

const labels = ['500', '1000'].flatMap(Steps => ['Chard', 'Dropstock'].map(LoRA => ({ Steps, LoRA, CFG: '4' })))

test('names with one value get no toggles', () => {
  assert.deepEqual(toggleGroups(labels, null), [
    { key: 'col:Steps', name: 'Steps', values: ['500', '1000'] },
    { key: 'col:LoRA', name: 'LoRA', values: ['Chard', 'Dropstock'] },
  ])
  assert.deepEqual(toggleGroups(null, null), [])
})

test('everything can be switched off', () => {
  assert.deepEqual(visibleIndices(4, 'col', labels, {}), [0, 1, 2, 3])
  assert.deepEqual(visibleIndices(4, 'col', labels, { 'col:LoRA': ['Dropstock'] }), [0, 2])
  assert.deepEqual(visibleIndices(4, 'col', labels, { 'col:LoRA': ['Chard', 'Dropstock'] }), [])
  // The other side's values, and values that are gone, change nothing.
  assert.deepEqual(visibleIndices(4, 'col', labels, { 'row:LoRA': ['Chard'], 'col:LoRA': ['Skate'] }), [0, 1, 2, 3])
})

test('headings nest, and drop a name once it stops varying', () => {
  assert.deepEqual(headingLevels(labels, [0, 1, 2, 3]), [
    { name: 'Steps', runs: [{ value: '500', start: 0, span: 2 }, { value: '1000', start: 2, span: 2 }] },
    { name: 'LoRA', runs: ['Chard', 'Dropstock', 'Chard', 'Dropstock'].map((value, start) => ({ value, start, span: 1 })) },
  ])
  assert.deepEqual(headingLevels(labels, [2, 3]).map(level => level.name), ['LoRA'])
  assert.deepEqual(headingLevels(labels, [2]), [])
  assert.deepEqual(varyingNames(labels, []), [])
})

test('labels that do not match the grid are ignored', () => {
  assert.equal(readLabels(labels, 3), null)
  assert.equal(readLabels(['500'], 1), null)
  assert.equal(readLabels(undefined, 0), null)
  assert.deepEqual(readLabels([{ Steps: 500 }], 1), [{ Steps: '500' }])
})

test('a bare number keeps its name', () => {
  assert.equal(labelText({ Steps: '500', LoRA: 'Chard' }, ['Steps', 'LoRA']), 'Steps 500 · Chard')
})
