import assert from 'node:assert/strict'
import test from 'node:test'
import { applySelectionBrushSegment, findSelectionBrushSlivers } from './selectionBrush.ts'

function blankMask(width: number, height: number, alpha = 0) {
  const pixels = new Uint8ClampedArray(width * height * 4)
  for (let index = 3; index < pixels.length; index += 4) pixels[index] = alpha
  return pixels
}

test('painting the same selection-brush segment twice does not build opacity', () => {
  const pixels = blankMask(20, 12)
  const args = [
    pixels,
    20,
    12,
    { x: 3, y: 6 },
    { x: 17, y: 6 },
    5.25,
    'add',
  ] as const

  applySelectionBrushSegment(...args)
  const firstPass = pixels.slice()
  applySelectionBrushSegment(...args)

  assert.deepEqual(pixels, firstPass)
  assert.equal(pixels[(6 * 20 + 10) * 4 + 3], 255)
  assert.ok(pixels[(0 * 20 + 10) * 4 + 3] > 0)
  assert.ok(pixels[(0 * 20 + 10) * 4 + 3] < 255)
})

test('erasing the same selection-brush segment twice does not build removal', () => {
  const pixels = blankMask(20, 12, 255)
  const args = [
    pixels,
    20,
    12,
    { x: 3, y: 6 },
    { x: 17, y: 6 },
    5.25,
    'subtract',
  ] as const

  applySelectionBrushSegment(...args)
  const firstPass = pixels.slice()
  applySelectionBrushSegment(...args)

  assert.deepEqual(pixels, firstPass)
  assert.equal(pixels[(6 * 20 + 10) * 4 + 3], 0)
  assert.ok(pixels[(0 * 20 + 10) * 4 + 3] > 0)
  assert.ok(pixels[(0 * 20 + 10) * 4 + 3] < 255)
})

const OPEN = { left: true, top: true, right: true, bottom: true }

/** A 20x12 mask, solid wherever `covered` says. */
function maskFrom(covered: (x: number, y: number) => boolean) {
  const pixels = blankMask(20, 12)
  for (let y = 0; y < 12; y++) for (let x = 0; x < 20; x++) {
    if (covered(x, y)) pixels[(y * 20 + x) * 4 + 3] = 255
  }
  return pixels
}
const at = (x: number, y: number) => y * 20 + x

test('a sliver between brush passes closes, a deliberate gap does not', () => {
  const sliver = (x: number, y: number) => y === 5 && x >= 4 && x < 9
  const gap = (x: number, y: number) => y >= 3 && y < 9 && x >= 12 && x < 18
  const mask = maskFrom((x, y) => !sliver(x, y) && !gap(x, y))
  const found = findSelectionBrushSlivers(mask, mask, 20, 12, 'add', 2, OPEN)
  assert.ok(found.includes(at(4, 5)) && found.includes(at(8, 5)))
  assert.ok(!found.includes(at(14, 5)))
})

test('slivers the stroke did not touch are left alone', () => {
  const mask = maskFrom((x, y) => !(y === 5 && x === 4))
  const stroke = maskFrom(x => x > 10)
  assert.deepEqual(findSelectionBrushSlivers(mask, stroke, 20, 12, 'add', 2, OPEN), [])
})

test('a sliver running into the rest of the image is not enclosed', () => {
  const mask = maskFrom((_, y) => y !== 0)
  assert.deepEqual(findSelectionBrushSlivers(mask, mask, 20, 12, 'add', 2, OPEN), [])
  const atImageEdge = { ...OPEN, top: false, left: false, right: false }
  assert.ok(findSelectionBrushSlivers(mask, mask, 20, 12, 'add', 2, atImageEdge).length >= 20)
})

test('an erasing stroke clears the slivers of selection it left behind', () => {
  const mask = maskFrom((x, y) => y === 5 && x >= 4 && x < 9)
  const stroke = maskFrom((x, y) => !(y === 5 && x >= 4 && x < 9))
  assert.ok(findSelectionBrushSlivers(mask, stroke, 20, 12, 'subtract', 2, OPEN).includes(at(6, 5)))
})
