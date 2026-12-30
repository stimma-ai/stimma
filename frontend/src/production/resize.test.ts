import assert from 'node:assert/strict'
import test from 'node:test'
import { boxChange, endsChange, gripsFor, grown, heldGrowth, heldInFrame, isOn, movedPlace, posedPoint, pulled, pulledPosed, wayOf, wholeChange } from './resize.ts'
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

test('words keep their lines however large they are pulled', () => {
  const words = () => ({ id: 't', kind: 'text', size: 1, font_size: 40, look_style: { wrap: 0.88 } }) as unknown as TextItem
  const wrap = (h: number, w: number, k: number) => wholeChange(words(), { x: 100, y: 100, w, h }, { x: 100, y: 100, w: w * k, h: h * k }, frame).style?.wrap
  assert.equal(wrap(50, 400, 1.5), undefined)
  assert.ok(wrap(50, 700, 1.5)! > 1.05)
  // On several lines, they break where they did: larger or smaller.
  assert.ok(Math.abs(wrap(100, 800, 1.5)! - 1.32) < 0.01 && Math.abs(wrap(100, 800, 0.5)! - 0.44) < 0.01)
  // A lower third made smaller and then as large as it was has the lines it had.
  const lower = graphic({ type: 'lower_third', box: [0.06, 0.74, 0.5, 0.14] }, { font_size: 40, look_style: { wrap: 0.88 } })
  const [big, small] = [{ x: 60, y: 380, w: 200, h: 60 }, { x: 60, y: 410, w: 100, h: 30 }]
  const less = wholeChange(lower, big, small, frame)
  assert.deepEqual([less.size, less.style], [0.5, { wrap: 0.44 }])
  const back = wholeChange({ ...lower, size: 0.5, font_size: 20, look_style: { wrap: 0.44 } } as GraphicItem, small, big, frame)
  assert.deepEqual([back.size, back.style], [1, { wrap: 0.88 }])
  // Drawn in whole pixels, a line as wide as it may be still fits: 43 px halved is 22.
  const wide = { x: 60, y: 380, w: 870, h: 60 }
  const half = wholeChange({ ...lower, font_size: 43 } as GraphicItem, wide, { ...wide, w: 435, h: 30 }, frame)
  assert.ok(half.style!.wrap! > 0.87 * (22 / 43))
  assert.deepEqual(heldInFrame({ x: 900, y: 0, w: 400, h: 100 }, frame), { x: 800, y: 0, w: 400, h: 100 })
})

test('turned and scaled by its keyframes, the corner across still stays', () => {
  const m = { dx: 40, dy: -10, rotation: 30, scale: 0.5, opacity: 1 }
  const from = { x: 300, y: 200, w: 200, h: 100 }
  const to = pulledPosed(from, 50, 20, m, (x, y) => pulled(from, grip('bottom-right'), x, y, 4))
  const cornerOf = (r: typeof from) => posedPoint([r.x, r.y], [r.x + r.w / 2, r.y + r.h / 2], m)
  near(cornerOf(to), cornerOf(from))
  const far = (r: typeof from) => posedPoint([r.x + r.w, r.y + r.h], [r.x + r.w / 2, r.y + r.h / 2], m)
  near(far(to), [far(from)[0] + 50, far(from)[1] + 20])
})

test('a circle is taken hold of by what is seen of it, not by its corners', () => {
  const ring = graphic({ type: 'callout', kind: 'circle' })
  const still = { dx: 0, dy: 0, rotation: 0, scale: 1, opacity: 1 }
  const own = { x: 400, y: 200, w: 200, h: 100 }
  assert.ok(isOn(ring, own, [380, 250], still, 4))
  assert.ok(!isOn(ring, own, [385, 190], still, 4))
  assert.ok(isOn(graphic({ type: 'shape' }), own, [402, 202], still, 4))
})
