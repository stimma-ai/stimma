// The dope sheet's arithmetic: keys moved, snapped, picked in a box, taken out,
// eased and added, and what that writes into the draft (one undo step).
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  addedKey, applyLists, easedKeys, keySig, keysInBox, keysOf, moments, moveRange, movedKeys, parseRef, refName, remapPicks, removedKeys, snapDt, stackOf, storable, valueNow,
  type Animated,
} from './dopeSheet.ts'
import { valueAt, type Key } from './motion.ts'
import { emptyEdits } from './edits.ts'
import { emptyHistory, record, undoStep } from './history.ts'

// Words 4 s long from 2 s in: a pop in (opacity and scale) and a fade out counted from the end.
const title = (): Animated => ({
  id: 'title', start: 2, duration: 4,
  motion: {
    keys: {
      opacity: [[0, 0, 'linear'], [0.5, 1, 'out'], [-0.5, 1, 'linear'], [-0.0001, 0, 'in']],
      scale: [[0, 0.6, 'linear'], [0.5, 1, 'overshoot']],
    },
    enter: { kind: 'pop', dur: 0.5 },
  },
  ov: null,
})
const ref = (prop: string, i: number, id = 'title') => ({ id, prop, i })

test('keys sit where they are in the video, the ones before the end counted back from it', () => {
  const ks = keysOf(title())
  assert.deepEqual(ks.map(k => [k.prop, k.at]), [['opacity', 2], ['opacity', 2.5], ['opacity', 5.5], ['opacity', 5.9999], ['scale', 2], ['scale', 2.5]])
  assert.deepEqual(parseRef(refName(ref('scale', 1))), ref('scale', 1))
  // The summary row: one mark per moment.
  assert.deepEqual(moments(title()).map(m => [m.at, m.keys.length]), [[2, 2], [2.5, 2], [5.5, 1], [5.9999, 1]])
})

test('a moved key changes its own property only, and values elsewhere stay', () => {
  const it = title()
  const lists = movedKeys([it], [ref('opacity', 1)], 0.25).lists
  assert.deepEqual(Object.keys(lists.title), ['opacity'])
  assert.deepEqual(lists.title.opacity[1], [0.75, 1, 'out'])
  // The rest of the list is as it was, in the same order.
  assert.deepEqual(lists.title.opacity.filter((_, i) => i !== 1), it.motion!.keys.opacity.filter((_, i) => i !== 1))
  // Past where the moved key was and before the exit, the value is the same.
  const moved = lists.title.opacity as Key[]
  for (const t of [0.75, 1, 2, 3.4]) assert.equal(valueAt(moved, t, 4, 1), valueAt(it.motion!.keys.opacity as Key[], t, 4, 1))
})

test('keys counted from the end stay counted from the end, and nothing leaves its item', () => {
  const it = title()
  const lists = movedKeys([it], [ref('opacity', 2), ref('opacity', 3)], -1).lists
  assert.deepEqual(lists.title.opacity.slice(2), [[-1.5, 1, 'linear'], [-1.0001, 0, 'in']])
  // Later than the end: the group stops where its last key reaches the end.
  assert.deepEqual(moveRange([it], [ref('opacity', 2), ref('opacity', 3)]).map(v => Math.round(v * 1e4) / 1e4), [-3.5, 0.0001])
  const late = movedKeys([it], [ref('opacity', 2), ref('opacity', 3)], 2).lists
  assert.deepEqual(late.title.opacity.slice(2), [[-0.4999, 1, 'linear'], [-0.0001, 0, 'in']])
  // Earlier than the start: it stops at the start, the keys keep their spacing.
  // Landing on the keys at the start, they take their places.
  const early = movedKeys([it], [ref('opacity', 1), ref('scale', 1)], -2).lists
  assert.deepEqual([early.title.opacity[0], early.title.scale], [[0, 1, 'out'], [[0, 1, 'overshoot']]])
})

test('keys of several items move together', () => {
  const a = title()
  const b = { ...title(), id: 'name', start: 7, duration: 2 }
  const lists = movedKeys([a, b], [ref('scale', 1), ref('scale', 1, 'name')], 0.5).lists
  assert.deepEqual([lists.title.scale[1][0], lists.name.scale[1][0]], [1, 1])
})

test('a dragged key catches on the playhead, other keys and beats, else on a frame; held free it does not', () => {
  const opts = { stops: [3, 3.6], pps: 100, snapPx: 6, fps: 24 }
  // 2.5 + 0.47 = 2.97: within 6 px of the playhead at 3.
  assert.equal(snapDt(2.5, 0.47, opts), 0.5)
  // The nearer of two stops wins.
  assert.equal(snapDt(2.5, 1.08, { ...opts, stops: [3.55, 3.6] }), 1.1)
  // Nothing close: the nearest frame (24 fps).
  assert.equal(snapDt(2.5, 0.2, opts), Math.round((Math.round(2.7 * 24) / 24 - 2.5) * 1e4) / 1e4)
  assert.equal(snapDt(2.5, 0.2123, { ...opts, free: true }), 0.2123)
})

test('a box picks the keys between its times', () => {
  const ks = keysOf(title())
  assert.deepEqual(keysInBox(ks, 2.6, 1.9).map(k => k.name), ['title|opacity|0', 'title|opacity|1', 'title|scale|0', 'title|scale|1'])
})

test('taking keys out, easing them and adding one', () => {
  const it = title()
  assert.deepEqual(removedKeys([it], [ref('scale', 0), ref('scale', 1)]).lists.title.scale, [])
  assert.deepEqual(removedKeys([it], [ref('opacity', 0)]).lists.title.opacity.length, 3)
  assert.deepEqual(easedKeys([it], [ref('scale', 1)], 'snappy').lists.title.scale, [[0, 0.6, 'linear'], [0.5, 1, 'snappy']])
  // A key at 0.25 s at the value there now, at the end of the list; the curve passes through it.
  const added = addedKey(it, 'scale', 0.25).lists.title.scale
  assert.equal(added.length, 3)
  assert.equal(added[2][0], 0.25)
  assert.ok(Math.abs(Number(added[2][1]) - Number(valueNow(it, 'scale', 0.25))) < 1e-4)
  // Where there is one already, none is added.
  assert.deepEqual(addedKey(it, 'scale', 0.5), { lists: {}, picks: [] })
  // A property with no keys starts from how it is drawn.
  assert.deepEqual(addedKey(it, 'rotation', 1).lists.title.rotation, [[1, 0, 'smooth']])
  assert.equal(valueNow({ ...it, look_style: { fill: '#000000' }, motion: { keys: { color: [[0, '#000000', 'linear'], [1, '#FFFFFF', 'linear']] } } }, 'color', 0.5), '#808080')
})

test('a change writes the hand motion over what was set, keeps the ways in and out, and is one undo step', () => {
  const it = { ...title(), ov: { motion: { enter: { kind: 'fade' }, keys: { rotation: [[0, 5, 'smooth']] } } } } as Animated
  const before = emptyEdits()
  const after = applyLists(before, [it], movedKeys([it], [ref('opacity', 1), ref('scale', 1)], 0.25).lists)
  const motion = after.overrides.title.motion as any
  assert.deepEqual(motion.enter, { kind: 'fade' })
  assert.deepEqual(motion.keys.rotation, [[0, 5, 'smooth']])
  assert.deepEqual([motion.keys.opacity[1][0], motion.keys.scale[1][0]], [0.75, 0.75])
  const h = record(emptyHistory(), before, after)
  assert.equal(h.undo.length, 1)
  const back = undoStep(h, after)!
  assert.deepEqual(back.draft, before)
  // A second change builds on the draft, not on what came saved.
  const again = applyLists(after, [it], easedKeys([it], [ref('rotation', 0)], 'linear').lists)
  assert.deepEqual((again.overrides.title.motion as any).keys.opacity[1][0], 0.75)
})

test('a key moved onto another of its property takes its place, and its value is the one that holds', () => {
  const it = title()
  // The fade-out's first key (3.5 s) dragged onto the fade-in's end (0.5 s).
  const { lists, picks } = movedKeys([it], [ref('opacity', 2)], -3)
  assert.deepEqual(lists.title.opacity, [[0, 0, 'linear'], [-3.5, 1, 'linear'], [-0.0001, 0, 'in']])
  // The moved key is picked where it went.
  assert.deepEqual(picks, [{ ref: ref('opacity', 1), key: [-3.5, 1, 'linear'] }])
  // Another property's key at that moment stays.
  assert.equal(movedKeys([it], [ref('opacity', 2)], -3).lists.title.scale, undefined)
})

test('picks stay on their keys when a list is reordered, and go when they cannot be told apart', () => {
  const it = title()
  const pick = (i: number) => ({ ref: ref('opacity', i), sig: keySig(it.motion!.keys.opacity[i] as Key) })
  // The Motion panel sorts the list when it adds a key: the same keys at new places.
  const sorted = { ...it, motion: { keys: { ...it.motion!.keys, opacity: [[0, 0, 'linear'], [0.25, 0.5, 'smooth'], [0.5, 1, 'out'], [-0.5, 1, 'linear'], [-0.0001, 0, 'in']] } } } as Animated
  assert.deepEqual(remapPicks([sorted], [it], [pick(1), pick(3)]).map(p => p.ref.i), [2, 4])
  // Two keys alike: which one it was can't be told, so it is let go.
  const twins = { ...it, motion: { keys: { opacity: [[0.5, 1, 'out'], [0, 0, 'linear'], [0.5, 1, 'out']] } } } as Animated
  assert.deepEqual(remapPicks([twins], [it], [pick(1)]), [])
  // Still where it was: it stays.
  assert.deepEqual(remapPicks([twins], [twins], [{ ref: ref('opacity', 2), sig: keySig([0.5, 1, 'out']) }]).map(p => p.ref.i), [2])
  // Another key just like it took the old place: it can't be told which was picked.
  const one = { ...it, motion: { keys: { opacity: [[0, 0, 'linear'], [0.5, 1, 'out']] } } } as Animated
  const doubled = { ...it, motion: { keys: { opacity: [[0, 0, 'linear'], [0.5, 1, 'out'], [0.5, 1, 'out']] } } } as Animated
  assert.deepEqual(remapPicks([doubled], [one], [pick(1)]), [])
  // Its item gone: gone.
  assert.deepEqual(remapPicks([], [it], [pick(1)]), [])
})

test('a key added on an overshoot holds a value the program takes, and colors are written as it takes them', () => {
  const it = { ...title(), motion: { keys: { opacity: [[0, 0, 'linear'], [1, 1, 'overshoot']] } } } as Animated
  assert.ok(Number(valueNow(it, 'opacity', 0.8)) > 1)
  const key = addedKey(it, 'opacity', 0.8).lists.title.opacity[2]
  assert.deepEqual(key, [0.8, 1, 'smooth'])
  assert.equal(storable('rotation', -5000), -3600)
  assert.equal(storable('color', '#abc'), '#AABBCC')
  assert.equal(storable('color', '#a1b2c3'), '#A1B2C3')
})

test('a key past the end of an item made shorter is drawn and moved from its end, and lands where it was shown', () => {
  const it = { ...title(), duration: 1, motion: { keys: { rotation: [[0, -8, 'linear'], [2, 0, 'overshoot']] } } } as Animated
  const k = keysOf(it, 'rotation')[1]
  assert.equal(k.at, 3)
  assert.equal(k.past, true)
  assert.deepEqual(moveRange([it], [ref('rotation', 1)]), [-1, 0])
  // Dragged 0.1 s earlier: it lands 0.1 s before the end, where the drag showed it.
  assert.deepEqual(movedKeys([it], [ref('rotation', 1)], -0.1).lists.title.rotation[1], [0.9, 0, 'overshoot'])
})

test('keys past the end moved together land as one, never two at a moment', () => {
  const it = { ...title(), duration: 1, motion: { keys: { rotation: [[3, 5, 'out'], [0, -8, 'linear'], [2, 0, 'overshoot']] } } } as Animated
  const { lists, picks } = movedKeys([it], [ref('rotation', 0), ref('rotation', 2)], -0.1)
  // The last in time stays, as it is what held after them.
  assert.deepEqual(lists.title.rotation, [[0.9, 5, 'out'], [0, -8, 'linear']])
  assert.deepEqual(picks.map(p => p.ref.i), [0])
  // A key counted from the end (0.0001 s before it) and one at the end are at one moment.
  const end = { ...title(), motion: { keys: { opacity: [[3, 1, 'out'], [-0.0001, 0, 'in']] } } } as Animated
  assert.deepEqual(movedKeys([end], [ref('opacity', 0)], 1).lists.title.opacity, [[4, 1, 'out']])
})

test('the keys drawn in one place, in time order, with where each really is', () => {
  const it = { ...title(), duration: 1, motion: { keys: { rotation: [[3, 5, 'out'], [0, -8, 'linear'], [2, 0, 'overshoot']] } } } as Animated
  assert.deepEqual(stackOf(keysOf(it, 'rotation'), refName(ref('rotation', 0))).map(k => [k.i, k.at, k.real]), [[2, 3, 4], [0, 3, 5]])
  assert.deepEqual(stackOf(keysOf(it, 'rotation'), refName(ref('rotation', 1))).map(k => k.i), [1])
})

test('a color sampled on an overshoot stays a color', () => {
  const it = { ...title(), motion: { keys: { color: [[0, '#FFFFFF', 'linear'], [1, '#000000', 'overshoot']] } } } as Animated
  assert.equal(addedKey(it, 'color', 0.8).lists.title.color[2][1], '#000000')
  const up = { ...title(), motion: { keys: { color: [[0, '#000000', 'linear'], [1, '#FFFFFF', 'overshoot']] } } } as Animated
  assert.equal(valueNow(up, 'color', 0.8), '#FFFFFF')
})
