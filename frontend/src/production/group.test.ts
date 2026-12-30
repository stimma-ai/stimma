import assert from 'node:assert/strict'
import test from 'node:test'
import { STILL, boxNow, heldMove, heldScale, isBackdrop, layerNow, movedChange, outlineOf, pulledBy, scaledBox, scaledChange, withoutSize, type GroupChange, type Member } from './group.ts'
import { effective } from './effective.ts'
import { mergeStyle } from './textStyle.ts'
import type { GraphicItem, Rect, TextItem, VisualItem } from './types'

const frame = { width: 1000, height: 500 }
const near = (a: readonly number[], b: readonly number[], by = 0.2) => a.forEach((v, i) => assert.ok(Math.abs(v - b[i]) < by, `${a} is not ${b}`))
const list = (r: Rect) => [r.x, r.y, r.w, r.h]
const text = (id: string, box: Rect, more: object = {}) =>
  ({ id, kind: 'text', track: 'text', start: 0, duration: 2, size: 1, font_size: 40, look_style: { wrap: 0.88 }, image: { bbox: box }, ...more }) as unknown as TextItem
const graphic = (id: string, element: Record<string, any>, more: object = {}) => {
  const [x, y, w, h] = element.box || [0, 0, 0, 0]
  return ({ id, kind: 'graphic', track: 'text', start: 0, duration: 2, size: 1, placed: null, element, image: { bbox: { x: x * 1000, y: y * 500, w: w * 1000, h: h * 500 } }, ...more }) as unknown as GraphicItem
}
const member = (it: TextItem | GraphicItem, more: Partial<Member> = {}): Member => ({ it, box: it.image!.bbox!, pose: STILL, onScreen: true, ...more })
/** Where it is with the change made by hand, as the editor and the program have it. */
function after(m: Member, change: GroupChange): Rect {
  const it = m.it as TextItem | GraphicItem
  const now = effective(it, k => ({ ...it.ov, ...change } as any)[k])
  return boxNow(it, now, frame)!
}

const title = text('title', { x: 300, y: 190, w: 400, h: 60 })
const sub = text('sub', { x: 350, y: 295, w: 300, h: 20 })
const rule = graphic('rule', { type: 'shape', shape: 'rect', box: [0.44, 0.55, 0.12, 0.006] })
const arrow = graphic('arrow', { type: 'arrow', start: [0.1, 0.9], end: [0.3, 0.6], bend: 0.4, width: 0.01 }, { image: { bbox: { x: 100, y: 300, w: 200, h: 150 } } })
const pip = { id: 'pip', kind: 'clip', track: 'V2', start: 0, duration: 2 } as unknown as VisualItem
const template = [title, sub, rule].map(i => member(i))

test('a title, its line and its subtitle move by the same amount', () => {
  for (const m of template) {
    const to = after(m, movedChange(m, 60, -30, frame))
    near(list(to), [m.box.x + 60, m.box.y - 30, m.box.w, m.box.h])
  }
  // The nearest to the edge stops all of them, so they stay apart as they were.
  assert.deepEqual(heldMove(template, 2000, 2000, frame), [500, 195])
  assert.deepEqual(heldMove(template, 10, -10, frame), [10, -10])
  // One that is out already does not hold the others, and a picture on top keeps a part in the frame.
  const out = member(text('far', { x: 1100, y: 100, w: 100, h: 20 }))
  assert.equal(heldMove([out], 50, 0, frame)[0], 0)
  assert.equal(heldMove([out], -50, 0, frame)[0], -50)
  assert.deepEqual(heldMove([{ it: pip, box: { x: 700, y: 50, w: 200, h: 100 }, pose: STILL, onScreen: true }], 999, 999, frame), [260, 430])
})

test('pulled from a corner, everything grows about the one across from it', () => {
  const outline = outlineOf(template)!
  assert.deepEqual(list(outline), [300, 190, 400, 125])
  for (const [about, k] of [[[300, 190], 1.2], [[700, 315], 0.6]] as Array<[[number, number], number]>) {
    for (const m of template) {
      const to = scaledBox(m, about, k)
      near(list(to), [about[0] + (m.box.x - about[0]) * k, about[1] + (m.box.y - about[1]) * k, m.box.w * k, m.box.h * k], 1e-6)
      const made = after(m, scaledChange(m, to, frame))
      near(list(made), list(to), 0.5)
    }
  }
  // Words stay on their lines: they may be wider by as much.
  const two = member(text('two', { x: 100, y: 100, w: 800, h: 100 }))
  const wrap = (k: number) => mergeStyle(two.it.look_style as any, scaledChange(two, scaledBox(two, [100, 100], k), frame).style!).wrap
  assert.ok(Math.abs(wrap(1.5) - 1.32) < 0.01 && Math.abs(wrap(0.5) - 0.44) < 0.01)
})

test('an arrow, its thickness and a picture on top grow with the rest', () => {
  const now = effective(arrow, k => ({ element: { bend: 0.5 } } as any)[k]) as GraphicItem
  const box = boxNow(arrow, now, frame)!
  // Its line goes further out than its two ends.
  assert.ok(box.x <= 100 && box.y <= 300 && box.x + box.w >= 300 && box.y + box.h >= 450)
  const m = member(arrow)
  const c = scaledChange(m, scaledBox(m, [100, 450], 0.5), frame, { color: '#FF0000' })
  const el = (effective(arrow, k => (c as any)[k]) as GraphicItem).element
  near(el.start, [0.1, 0.9], 1e-3)
  near(el.end, [0.2, 0.75], 1e-3)
  assert.deepEqual(c.element, { width: 0.005 })
  const p: Member = { it: pip, box: { x: 600, y: 50, w: 200, h: 100 }, pose: STILL, onScreen: true }
  const { place } = scaledChange(p, scaledBox(p, [100, 450], 0.5), frame)
  assert.deepEqual(place, { x: 0.4, y: 0.55, w: 0.1 })
  assert.deepEqual(layerNow(p.box, place, frame), { x: 350, y: 250, w: 100, h: 50 })
})

test('an arrow straight up or across, which has no width or height, is sized like any other', () => {
  for (const [end, box] of [[[0.2, 0.6], { x: 200, y: 100, w: 0, h: 200 }], [[0.6, 0.2], { x: 200, y: 100, w: 400, h: 0 }]] as Array<[number[], Rect]>) {
    const m = member(graphic('straight', { type: 'arrow', start: [0.2, 0.2], end, bend: 0, width: 0.01 }, { image: { bbox: box } }))
    const c = scaledChange(m, scaledBox(m, [200, 100], 0.5), frame)
    assert.equal(c.size, 0.5)
    assert.deepEqual(c.element, { width: 0.005 })
    near(list(after(m, c)), [200, 100, box.w / 2, box.h / 2])
    assert.equal(pulledBy(box, { id: 'bottom-right', x: 1, y: 1 }, box.w / 2, box.h / 2), 1.5)
  }
})

test('outlines, glows and shadows keep their share, over what the hand set in them', () => {
  const it = graphic('box', { type: 'shape', box: [0.2, 0.2, 0.2, 0.2], stroke: { paint: '#FFFFFF', width: 0.01 }, glow: null, shadow: { blur: 0.02, x: 0, y: 0.01, color: '#000000' } })
  const m = member(it)
  const hand = { stroke: { paint: '#FFFFFF' }, fill: '#123456' }
  const c = scaledChange(m, scaledBox(m, [200, 100], 2), frame, hand)
  assert.deepEqual(c.element, { stroke: { paint: '#FFFFFF', width: 0.02 }, shadow: { blur: 0.04, x: 0, y: 0.02 } })
  // Taken back, what else the hand set is still there.
  assert.deepEqual(withoutSize({ ...hand, ...c.element, box: [0, 0, 1, 1] }, true), { stroke: { paint: '#FFFFFF' }, fill: '#123456', shadow: {} })
  assert.deepEqual(withoutSize({ box: [0, 0, 1, 1], width: 0.02 }, false), { width: 0.02 })
})

test('no one of them grows or goes past what it can', () => {
  // Words may be 0.4 to 3 times their size, and one that is twice as large already only 1.5 times more.
  const large = member(text('large', { x: 400, y: 200, w: 200, h: 40 }, { size: 2, ov: { size: 2 } }))
  assert.equal(heldScale([...template, large], [500, 250], 9, frame), 1.5)
  assert.equal(heldScale(template, [500, 250], 0.1, frame), 0.4)
  // Their middles stay in the frame: from the top left corner of the frame, the lowest stops first.
  assert.ok(Math.abs(heldScale(template, [0, 0], 3, frame) - 500 / 305) < 1e-6)
})

test('with keyframes, what is seen now is what goes where it is dragged', () => {
  const pose = { dx: 80, dy: 10, rotation: 90, scale: 0.5, opacity: 1 }
  const m = member(title, { pose })
  // Turned upright and half as large, 80 to the right.
  near(list(outlineOf([m])!), [565, 130, 30, 200], 1e-6)
  const to = scaledBox(m, [500, 100], 2)
  near([to.x + to.w / 2 + 80, to.y + to.h / 2 + 10], [500 + 80 * 2, 100 + 130 * 2], 1e-6)
  near(list(outlineOf([m], new Map([['title', to]]))!), [630, 160, 60, 400], 1e-6)
})

test('what is off screen goes along, and only what is on screen is outlined', () => {
  const later = member(text('later', { x: 400, y: 420, w: 200, h: 30 }), { onScreen: false })
  assert.deepEqual(outlineOf([member(title), later]), title.image!.bbox)
  assert.equal(outlineOf([later]), null)
  near(list(after(later, scaledChange(later, scaledBox(later, [300, 190], 1.1), frame))), [410, 443, 220, 33], 0.5)
})

test('a backdrop is over the whole frame, and only behind a template', () => {
  const whole = { x: 0, y: 0, w: 1000, h: 500 }
  assert.ok(isBackdrop({ part: 'background', template: { id: 't' } }, whole, frame))
  assert.ok(!isBackdrop({ part: 'background', template: { id: 't' } }, { ...whole, w: 500 }, frame))
  assert.ok(!isBackdrop({ part: 'title', template: { id: 't' } }, whole, frame))
  assert.ok(!isBackdrop({}, whole, frame))
})

test('changed again before the video is back, each is where the hand has it by now', () => {
  const m = member(title)
  const first = scaledChange(m, scaledBox(m, [300, 190], 1.2), frame)
  const now = effective(title, k => (first as any)[k]) as TextItem
  const box = boxNow(title, now, frame)!
  near(list(box), [300, 190, 480, 72])
  const second = movedChange({ ...m, it: now, box }, 20, 10, frame)
  near(second.position!, [0.56, 0.472], 1e-3)
})
