import { test } from 'node:test'
import assert from 'node:assert/strict'

import { assignPalette, hexToOklch, hueFamily, matchPalette, nextArrangement, orderForImage } from './palettes.js'

const color = name => ({ name, kind: 'color' })
const specs = [color('paper'), color('ink'), color('accent'), { name: 'border', kind: 'number' }]
const saved = { paper: '#f4efe6', ink: '#1b1b1b', accent: '#c0392b', border: 4 }

test('a bare palette is laid on by lightness: the paper stays the pale one', () => {
  const laid = assignPalette({ colors: ['#ff8800', '#fafafa', '#101820'] }, specs, saved)
  assert.deepEqual(laid, { ink: '#101820', accent: '#ff8800', paper: '#fafafa' })
})

test('a palette written for the image says which color goes where', () => {
  const laid = assignPalette({ name: 'Late show', colors: { paper: '#000000', ink: '#ffffff' } }, specs, saved)
  assert.deepEqual(laid, { paper: '#000000', ink: '#ffffff' })
})

test('a bare palette with fewer colors than controls repeats its lightest', () => {
  const laid = assignPalette({ colors: ['#ffffff', '#000000'] }, specs, saved)
  assert.equal(laid.ink, '#000000')
  assert.equal(laid.accent, '#ffffff')
  assert.equal(laid.paper, '#ffffff')
})

test('a palette matches its colors in any arrangement, ignoring case', () => {
  const palettes = [{ name: 'Sunset', colors: { paper: '#FFEEDD', ink: '#112233', accent: '#AA4400' } }]
  assert.equal(matchPalette(palettes, specs, { paper: '#112233', ink: '#aa4400', accent: '#ffeedd' })?.name, 'Sunset')
  assert.equal(matchPalette(palettes, specs, { paper: '#112233', ink: '#aa4400', accent: '#ffeede' }), null)
  // A bare list matches too.
  assert.equal(matchPalette([{ name: 'No. 7', colors: ['#aa4400', '#112233', '#ffeedd'] }], specs, { paper: '#112233', ink: '#aa4400', accent: '#ffeedd' })?.name, 'No. 7')
})

test('one color is never a palette', () => {
  assert.equal(matchPalette([{ name: 'One', colors: ['#ffffff'] }], [color('only')], { only: '#ffffff' }), null)
})

test('the next arrangement cycles through every order and back', () => {
  const start = { paper: '#aaaaaa', ink: '#bbbbbb', accent: '#cccccc' }
  const seen = new Set()
  let values = start
  for (let i = 0; i < 6; i++) {
    const order = ['paper', 'ink', 'accent'].map(name => values[name]).join()
    assert.ok(!seen.has(order), `repeated ${order} at step ${i}`)
    seen.add(order)
    values = nextArrangement(specs, values)
    // The same colors, only moved.
    assert.deepEqual(Object.values(values).sort(), Object.values(start).sort())
  }
  assert.equal(seen.size, 6)
  assert.deepEqual(values, start)
})

test('hue families', () => {
  assert.equal(hueFamily('#d8433b'), 'red')
  assert.equal(hueFamily('#ee8a2c'), 'orange')
  assert.equal(hueFamily('#f0cf3c'), 'yellow')
  assert.equal(hueFamily('#4f9d57'), 'green')
  assert.equal(hueFamily('#3d78c8'), 'blue')
  assert.equal(hueFamily('#8658b8'), 'purple')
  assert.equal(hueFamily('#e889ad'), 'pink')
  assert.equal(hueFamily('#8c8a86'), 'neutral')
  assert.equal(hueFamily('#ffffff'), 'neutral')
})

test('oklch lightness runs from black to white', () => {
  assert.ok(Math.abs(hexToOklch('#000000').l) < 1e-6)
  assert.ok(Math.abs(hexToOklch('#ffffff').l - 1) < 1e-3)
})

test('an image has its own browsing order, the same every time', () => {
  const library = Array.from({ length: 40 }, (_, i) => ({
    id: `pack/file/${i}`,
    colors: [`#${(i * 6).toString(16).padStart(2, '0')}2040`, `#f0${(i * 5).toString(16).padStart(2, '0')}e0`, `#80${(i * 3).toString(16).padStart(2, '0')}20`],
  }))
  const ids = seed => orderForImage(library, specs, saved, seed).map(row => row.id)
  assert.deepEqual(ids(17), ids(17))
  assert.notDeepEqual(ids(17), ids(18))
  assert.deepEqual([...ids(17)].sort(), library.map(row => row.id).sort())
})

test('palettes whose lights and darks sit where the image does come sooner', () => {
  const near = { id: 'near', colors: ['#f6f0e8', '#181818', '#b83a2e'] }
  const far = { id: 'far', colors: ['#7f7f7f', '#808080', '#818181'] }
  for (const seed of [1, 2, 3, 4, 5]) {
    assert.equal(orderForImage([far, near], specs, saved, seed)[0].id, 'near')
  }
})
