import assert from 'node:assert/strict'
import test from 'node:test'
import { boxChange, endsChange, gripsFor, grown, heldGrowth, movedPlace, pulled, wayOf, wholeChange } from './resize.ts'
import { effective } from './effective.ts'
import type { GraphicItem, TextItem } from './types'

const frame = { width: 1000, height: 500 }
const graphic = (element: Record<string, unknown>, more: Record<string, unknown> = {}) =>
  ({ id: 'g', kind: 'graphic', track: 'text', start: 0, duration: 2, size: 1, placed: null, element, ...more }) as unknown as GraphicItem
const near = (a: readonly number[], b: readonly number[]) => a.forEach((v, i) => assert.ok(Math.abs(v - b[i]) < 2e-4, `${a} is not ${b}`))
const grip = (id: string) => gripsFor('box', 500, 500, 20).find(g => g.id === id)!
/** The graphic as it is with the change made by hand. */
const after = (it: GraphicItem, change: object) => effective(it, k => ({ ...it.ov, ...change } as any)[k]) as GraphicItem

test('a box is pulled by its corners and sides, an arrow by its ends, words as a whole', () => {
  assert.equal(wayOf(graphic({ type: 'callout', kind: 'spotlight' })), 'box')
  assert.equal(wayOf(graphic({ type: 'arrow' })), 'ends')
  assert.equal(wayOf(graphic({ type: 'icon' })), 'whole')
  assert.equal(gripsFor('box', 300, 200, 20).length, 8)
  assert.equal(gripsFor('whole', 300, 200, 20).length, 4)
  // A thin bar keeps room to be moved by; something tiny has one grip.
  assert.deepEqual(gripsFor('box', 300, 8, 20).map(g => g.id), ['left', 'right', 'bottom'])
  assert.deepEqual(gripsFor('box', 10, 10, 20).map(g => g.id), ['bottom-right'])
})

test('what is across from the grip stays', () => {
  const r = { x: 100, y: 100, w: 200, h: 100 }
  assert.deepEqual(pulled(r, grip('right'), 50, 30, 4), { x: 100, y: 100, w: 250, h: 100 })
  assert.deepEqual(pulled(r, grip('top-left'), -20, 10, 4), { x: 80, y: 110, w: 220, h: 90 })
  assert.deepEqual(pulled(r, grip('top-left'), 900, 900, 4), { x: 296, y: 196, w: 4, h: 4 })
  assert.deepEqual(pulled(r, grip('bottom-right'), 200, 0, 4, true), { x: 100, y: 100, w: 400, h: 200 })
})

test('a box lands where it was let go, however it was moved and sized before', () => {
  const to = { x: 200, y: 50, w: 300, h: 100 }
  const box = [0.2, 0.1, 0.3, 0.2]
  const plain = graphic({ type: 'callout', kind: 'circle', box: [0.1, 0.1, 0.2, 0.2] }, { base: { center: [0.2, 0.2] } })
  const change = boxChange(plain, to, frame)
  assert.equal(change.position, undefined)
  near(after(plain, change).element.box, box)
  // Placed at (0.6, 0.6) and twice as large: its own box is [0.1, 0.1, 0.2, 0.2].
  const moved = graphic({ type: 'callout', kind: 'circle', box: [0.4, 0.4, 0.4, 0.4] }, { base: { center: [0.2, 0.2] }, placed: [0.6, 0.6], size: 2, ov: { position: [0.6, 0.6], size: 2 } })
  const second = after(moved, boxChange(moved, to, frame))
  near(second.element.box, box)
  assert.equal(second.size, 2)
  near(second.placed!, [0.35, 0.2])
})

test('one end of an arrow is moved, and the other stays', () => {
  const it = graphic({ type: 'arrow', start: [0.2, 0.8], end: [0.6, 0.4], bend: 0.3 }, { base: { center: [0.2, 0.2] }, placed: [0.4, 0.6], size: 1.5, ov: { position: [0.4, 0.6], size: 1.5 } })
  const el = after(it, endsChange(it, [0.2, 0.8], [0.9, 0.1])).element
  near(el.start, [0.2, 0.8])
  near(el.end, [0.9, 0.1])
})

test('words and lower thirds grow from what is across from the grip', () => {
  const text = { id: 't', kind: 'text', size: 1 } as unknown as TextItem
  const from = { x: 400, y: 200, w: 200, h: 100 }
  const c = wholeChange(text, from, grown(from, grip('bottom-right'), 1.5), frame)
  assert.equal(c.size, 1.5)
  near(c.position!, [0.55, 0.55])
  // Its words sit low in its box, which is what it is placed by.
  const lower = graphic({ type: 'lower_third', box: [0.06, 0.74, 0.5, 0.14] }, { base: { center: [0.31, 0.81] } })
  const words = { x: 60, y: 380, w: 200, h: 60 }
  near(wholeChange(lower, words, grown(words, grip('top-right'), 2), frame).position!, [0.56, 0.74])
  near(movedPlace(lower, words, 100, -50, frame), [0.41, 0.71])
  // No further than the server lets it.
  assert.equal(heldGrowth({ ...text, ov: { size: 2 } } as TextItem, 4), 1.5)
  assert.equal(heldGrowth(text, 0.1), 0.4)
})
