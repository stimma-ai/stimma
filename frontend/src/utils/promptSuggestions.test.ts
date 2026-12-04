import assert from 'node:assert/strict'
import test from 'node:test'

import { carryAdds, cleanSuggestions, insertAdd, NO_SUGGESTIONS, WAY_NAMES } from './promptSuggestions.ts'

test('a /suggest answer keeps well-formed phrases and adds', () => {
  const got = cleanSuggestions({
    phrases: [
      { from: 2, to: 8, text: 'farmer', kind: ' person ', way: 'detail', mode: 'kind', label: ' farmer ' },
      { from: 12, to: 21, text: 'short bob', kind: 'hairstyle', way: 'any', label: 'hairstyle' },
      { from: 30, to: 49, text: 'worn leather jacket', kind: 'jacket', way: 'detail', label: 4 },   // no label: its last two words
      { from: 0, to: 1, text: 'a', way: 'any', mode: 'one' },       // Any without a kind: Detail
      { from: 'x', to: 3, text: 'b' }, { from: 1, to: 2 }, null,
    ],
    adds: [
      { key: 'face', label: 'Face', at: 8, text: ' with <face>' },
      { key: 'camera', at: 25, text: ', <camera>' },                 // no label: its key
      { key: 'light', label: 'Light', at: 3, text: ', soft light' }, // no slot in it
      { key: 'x', label: 'X', at: 1.5, text: '<x>' }, { label: 'Y', at: 0, text: '<y>' }, 4,
    ],
  })
  assert.deepEqual(got.phrases, [
    { from: 2, to: 8, text: 'farmer', kind: 'person', way: 'detail', mode: 'kind', label: 'farmer' },
    { from: 12, to: 21, text: 'short bob', kind: 'hairstyle', way: 'any', mode: 'kind', label: 'hairstyle' },
    { from: 30, to: 49, text: 'worn leather jacket', kind: 'jacket', way: 'detail', mode: 'kind', label: 'leather jacket' },
    { from: 0, to: 1, text: 'a', kind: '', way: 'detail', mode: 'one', label: 'a' },
  ])
  assert.deepEqual(got.adds, [
    { key: 'face', label: 'Face', at: 8, text: ' with <face>' },
    { key: 'camera', label: 'camera', at: 25, text: ', <camera>' },
  ])
  assert.deepEqual(cleanSuggestions(null), NO_SUGGESTIONS)
  // An answer in the old shape gives nothing.
  assert.deepEqual(cleanSuggestions({ vary: [{ from: 2, to: 8, text: 'farmer', label: 'different farmers' }],
    looks: [{ text: 'documentary photo', label: 'documentary' }], adds: [{ text: 'carrying a basket', label: 'basket' }] }), NO_SUGGESTIONS)
})

test('each way has its name', () => {
  assert.deepEqual(WAY_NAMES, { detail: 'Add Detail', any: 'Add Variety' })
})

test('an add goes in where Suggest placed it, and says where its slot starts', () => {
  const prompt = 'a farmer in rural Vietnam'
  assert.deepEqual(insertAdd(prompt, { key: 'face', label: 'Face', at: 8, text: ' with <face>' }),
    { text: 'a farmer with <face> in rural Vietnam', slotAt: 14 })
  assert.deepEqual(insertAdd(prompt, { key: 'camera', label: 'Camera', at: 25, text: ', <camera>' }),
    { text: 'a farmer in rural Vietnam, <camera>', slotAt: 27 })
  assert.deepEqual(insertAdd('a woman with a bob', { key: 'face', label: 'Face', at: 13, text: '<face> and ' }),
    { text: 'a woman with <face> and a bob', slotAt: 13 })
  // A place past either end is held to the text.
  assert.equal(insertAdd('a cat', { key: 'camera', label: 'Camera', at: 99, text: ', <camera>' }).text, 'a cat, <camera>')
  assert.equal(insertAdd('a cat', { key: 'x', label: 'X', at: -3, text: '<x> ' }).text, '<x> a cat')
})

test('an add keeps its order when Suggest gives one', () => {
  const got = cleanSuggestions({ phrases: [], adds: [
    { key: 'setting', label: 'Setting', at: 5, text: ' in <setting>', order: 1 },
    { key: 'time', label: 'Time of day', at: 5, text: ' at <time of day>', order: 'x' },
  ] })
  assert.equal(got.adds[0].order, 1)
  assert.ok(!('order' in got.adds[1]))
})

test('taking an add carries the others: earlier ones stay, later ones move past and take their then words', () => {
  const face = { key: 'face', label: 'Face', at: 7, text: ' with <face>', order: 0 }
  const setting = { key: 'setting', label: 'Setting', at: 7, text: ' in <setting>', order: 1, then: ' in <setting>' }
  const camera = { key: 'camera', label: 'Camera', at: 13, text: ' <camera>', order: 2, then: ', <camera>' }
  // "A woman reads," taking Face: Setting at the same place moves past it, Camera moves along.
  assert.deepEqual(carryAdds([face, setting, camera], face, 7, 12),
    [{ ...setting, at: 19 }, { ...camera, at: 25 }])
  // Taking Setting: Face stays before it.
  assert.deepEqual(carryAdds([face, setting, camera], setting, 7, 13), [face, { ...camera, at: 26 }])
  // "A fox," taking Setting at the end: Camera after it takes its then words.
  const s2 = { ...setting, at: 6 }, c2 = { ...camera, at: 6 }
  const prompt = 'A fox,'
  const after = insertAdd(prompt, s2).text
  const [moved] = carryAdds([s2, c2], s2, 6, s2.text.length)
  assert.equal(insertAdd(after, moved).text, 'A fox, in <setting>, <camera>')
})

test('an add keeps the slot words that make it moot', () => {
  const got = cleanSuggestions({ phrases: [], adds: [{ key: 'light', label: 'Light', at: 5, text: ', <lighting>', order: 3, then: ', <lighting>', unless: ['camera', 3] }] })
  assert.deepEqual(got.adds[0].unless, ['camera'])
  assert.equal(got.adds[0].then, ', <lighting>')
})
